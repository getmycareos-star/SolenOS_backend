#!/usr/bin/env python3
"""Export the routes actually registered on the FastAPI application.

Run from backend/ after installing the backend package:
    python scripts/export_registered_routes.py --output ../artifacts/registered-routes.json

This is a runtime inventory, not a source-code grep. Consumer and persistence
fields use explicit path/module domain mappings; unresolved entries remain marked
REVIEW_REQUIRED. A domain mapping does not prove the exact frontend callsite,
handler write set, transaction boundary, authorization test or end-to-end evidence.
"""
from __future__ import annotations

import argparse
import ast
import inspect
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from fastapi.routing import APIRoute

try:
    # FastAPI >=0.137 preserves included routers as lazy route-tree nodes.
    # iter_route_contexts expands nested includes and returns effective prefixed paths.
    from fastapi.routing import iter_route_contexts
except ImportError:  # FastAPI <0.137 exposes a flattened app.routes list.
    iter_route_contexts = None

from app.main import PUBLIC_V1_ENDPOINTS, app


CONSUMER_DOMAINS = [
    ("/api/v1/privacy/requests/reviewer", ("internal", "Privacy reviewer workflow", "backend/app/api/privacy_requests.py")),
    ("/api/v1/security-incidents", ("internal", "Security incident operations", "backend/app/api/security_incidents.py")),
    ("/api/v1/assistant/evaluate-production", ("internal", "Production inference acceptance", "backend/scripts/run_production_qwen_evaluation.py")),
    ("/api/v1/assistant", ("frontend", "AI Companion assistance", "src/components/workflows/AICompanion.tsx")),
    ("/api/v1/sessions", ("frontend", "Anonymous session lifecycle", "src/api/client.ts")),
    ("/api/v1/accounts", ("frontend", "Optional account and recovery", "src/api/client.ts")),
    ("/api/v1/caregiver-access", ("frontend", "Caregiver invitations and permissions", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/privacy/requests", ("frontend", "Caregiver privacy requests", "src/app/workspace/settings/page.tsx")),
    ("/api/v1/transparency", ("internal", "Read-only information stewardship evidence bundle", "backend/app/services/transparency_evidence.py")),
    ("/api/v1/identity", ("frontend", "Session and device security", "src/app/workspace/settings/page.tsx")),
    ("/api/v1/evidence", ("frontend", "Daily Care and Documents evidence", "src/app/workspace/daily-care/page.tsx; src/app/workspace/documents/page.tsx")),
    ("/api/v1/upload", ("frontend", "Documents upload and download", "src/app/workspace/documents/page.tsx")),
    ("/api/v1/documents", ("frontend", "Documents extraction and review", "src/app/workspace/documents/page.tsx")),
    ("/api/v1/document", ("frontend", "Documents extraction and review", "src/app/workspace/documents/page.tsx")),
    ("/api/v1/capture", ("frontend", "Daily Care capture review", "src/components/workflows/CaptureAnalysisReview.tsx")),
    ("/api/v1/daily", ("frontend", "Daily Care capture and intelligence", "src/app/workspace/daily-care/page.tsx")),
    ("/api/v1/events", ("frontend", "Daily Care event history", "src/app/workspace/daily-care/page.tsx")),
    ("/api/v1/insights", ("frontend", "Living Care Record understanding", "src/components/mvp-workspace/LCRCurrentUnderstanding.tsx")),
    ("/api/v1/corrections", ("frontend", "Care Record correction history", "src/components/mvp-workspace/LCRCurrentUnderstanding.tsx")),
    ("/api/v1/observations", ("frontend", "Care Record observations and trends", "src/components/mvp-workspace/LCRCurrentUnderstanding.tsx")),
    ("/api/v1/conversation", ("frontend", "AI Companion conversation and retrieval", "src/components/workflows/AICompanion.tsx")),
    ("/api/v1/companion", ("frontend", "AI Companion care-report review", "src/components/workflows/AICompanion.tsx")),
    ("/api/v1/care-delta", ("frontend", "Persisted LCR change history", "src/components/mvp-workspace/CareChangeHistoryPanel.tsx")),
    ("/api/v1/change", ("frontend", "Change and situation review", "src/components/mvp-workspace/CareChangeHistoryPanel.tsx")),
    ("/api/v1/care-continuity", ("frontend", "Canonical Living Care Record", "src/components/mvp-workspace/LCRCurrentUnderstanding.tsx")),
    ("/api/v1/uncertainty", ("frontend", "Care Record gaps and contradictions", "src/components/mvp-workspace/LCRCurrentUnderstanding.tsx")),
    ("/api/v1/caregiver-profiles", ("frontend", "Caregiver network profiles", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/caregiver-roles", ("frontend", "Caregiver roles", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/caregiver-responsibilities", ("frontend", "Care responsibility assignment", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/caregiver-observations", ("frontend", "Caregiver observations", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/caregiver-perspectives", ("frontend", "Caregiver perspectives and conflicts", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/caregiver-handoffs", ("frontend", "Caregiver responsibility handoffs", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/caregiver-activities", ("frontend", "Caregiver activity history", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/caregiver-communications", ("frontend", "Caregiver communications", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/care-network", ("frontend", "Care network state and relationships", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/care-network-state", ("frontend", "Care network state", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/caregiver-contexts", ("frontend", "Caregiver context", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/responsibility-gaps", ("frontend", "Responsibility gaps", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/perspective-conflicts", ("frontend", "Perspective conflict review", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/duplicate-actions", ("frontend", "Duplicate action review", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/multi-caregiver-summary", ("frontend", "Multi-caregiver summary", "src/components/mvp-workspace/CaregiverAccessPanel.tsx")),
    ("/api/v1/appointments", ("frontend", "Appointment records and preparation", "src/app/workspace/appointments/page.tsx; src/components/workflows/AppointmentWorkspace.tsx")),
    ("/api/v1/appointment-workspaces", ("frontend", "Appointment preparation and outcome review", "src/app/workspace/appointments/page.tsx; src/components/workflows/AppointmentWorkspace.tsx")),
    ("/api/v1/handoff-drafts", ("frontend", "Care handoff drafts and sharing", "src/app/workspace/handoffs/page.tsx; src/components/workflows/CareHandoffSharing.tsx")),
    ("/api/v1/handoffs", ("frontend", "Care handoff delivery and acknowledgment", "src/app/workspace/handoffs/page.tsx; src/components/workflows/CareHandoffSharing.tsx")),
    ("/api/v1/open-loops", ("frontend", "Open Loops lifecycle", "src/app/workspace/open-loops/page.tsx")),
    ("/api/v1/reminders", ("frontend", "Care reminders", "src/app/workspace/reminders/page.tsx")),
    ("/api/v1/notifications", ("frontend", "Notifications and push subscriptions", "src/app/workspace/notifications/page.tsx")),
    ("/api/v1/registered-actions", ("frontend", "Approved care action lifecycle", "src/app/workspace/open-loops/page.tsx")),
    ("/api/v1/safety", ("internal", "Safety validation and escalation", "backend/app/api/safety.py")),
    ("/api/v1/causal", ("internal", "Evidence-bounded causal analysis", "backend/app/api/causal.py")),
    ("/api/v1/temporal", ("internal", "Temporal reasoning and provenance", "backend/app/api/v1.py")),
    ("/api/v1/time", ("frontend", "Caregiver time utilities", "src/api/client.ts")),
    ("/api/v1/share-intake", ("frontend", "Care handoff intake", "src/app/workspace/handoffs/page.tsx; src/components/workflows/CareHandoffSharing.tsx")),
    ("/api/v1/care-windows", ("frontend", "Daily Care timing context", "src/app/workspace/daily-care/page.tsx")),
    ("/api/v1/locations", ("frontend", "Care context location records", "src/app/workspace/daily-care/page.tsx")),
    ("/api/v1/transitions", ("frontend", "Care transition history", "src/components/mvp-workspace/LCRCurrentUnderstanding.tsx")),
    ("/api/v1/persons", ("frontend", "Care-recipient identity", "src/api/client.ts")),
    ("/api/v1/caregivers", ("frontend", "Caregiver identity", "src/api/client.ts")),
    ("/api/v1/reasoning-memory", ("intentionally_unused", "Legacy reasoning-memory CRUD route has no production frontend or internal HTTP consumer; LearningEngine uses the service/ORM directly; retain only pending deprecation review", "backend/app/services/learning.py")),
    ("/api/v1/reasoning", ("intentionally_unused", "Reasoning-summary API has no production frontend or internal HTTP consumer; LearningEngine is called directly by backend workflows", "backend/app/services/learning.py")),
    ("/api/v1/learning-events", ("intentionally_unused", "Learning-event listing is used by E2E verification only, not a production caregiver workflow; LearningEngine owns writes", "backend/app/services/learning.py")),
    ("/api/v1/feedback", ("frontend", "Caregiver feedback", "src/components/mvp-workspace/HelpImproveSolenos.tsx")),
    ("/api/v1/parse-time", ("frontend", "Caregiver time parsing", "src/api/client.ts")),
    ("/api/v1/situation", ("frontend", "Progressive care understanding", "src/app/workspace/daily-care/page.tsx; src/components/mvp-workspace/SituationResponsePanel.tsx")),
    ("/api/situation", ("frontend", "Progressive care understanding", "src/app/workspace/daily-care/page.tsx; src/components/mvp-workspace/SituationResponsePanel.tsx")),
    ("/api/lcr/orientation", ("frontend", "Returning-caregiver LCR orientation", "src/components/workflows/AICompanion.tsx")),
]

PERSISTENCE_DOMAINS = [
    ("/api/lcr/orientation", "Read-only CareAssertion/EvidenceObservation current-care projection; no writes"),
    ("/api/v1/timezones", "TimezoneContext records and caregiver time-zone preferences"),
    ("/api/v1/assistant/evaluate-production", "No care-record writes; synthetic-only inference acceptance"),
    ("/api/v1/assistant", "QwenBackgroundJob; QwenModelOutput; QwenSafetyEvaluation; AIOutputLCRProposal where caregiver review is required"),
    ("/api/v1/time", "No persistence; deterministic time utility"),
    ("/api/v1/parse-time", "No persistence; deterministic time parsing utility"),
    ("/api/v1/sessions", "AnonymousSession and identity audit records"),
    ("/api/v1/accounts", "CaregiverAccount and account recovery audit records"),
    ("/api/v1/caregiver-access", "CaregiverAccessGrant; invitation and access audit records"),
    ("/api/v1/privacy/requests", "PrivacyRequest; PrivacyExport; privacy delivery and audit records"),
    ("/api/v1/transparency", "Read-only projection of Evidence, EvidenceUpload, CaptureAnalysis, CareAssertion, Correction, audit and privacy records; no writes"),
    ("/api/v1/identity", "AnonymousSession; device and identity audit records"),
    ("/api/v1/security-incidents", "Security incident records and audit events"),
    ("/api/v1/evidence", "Evidence and evidence lineage; linked CareEvent/CareAssertion where applicable"),
    ("/api/v1/upload", "Original Evidence/file metadata and durable document storage"),
    ("/api/v1/documents", "Evidence; CaptureAnalysis; document proposals/reviews and accepted CareAssertion records"),
    ("/api/v1/document", "Evidence; CaptureAnalysis; document proposals/reviews and accepted CareAssertion records"),
    ("/api/v1/daily", "CareEvent; Evidence; CaptureAnalysis; CareDeltaRun; CareAssertion and reconciliation records"),
    ("/api/v1/events", "CareEvent and linked Evidence; downstream assertion/reconciliation records"),
    ("/api/v1/conversation", "ConversationSession; ConversationMessage; review proposals only when explicitly created"),
    ("/api/v1/companion", "AIOutputLCRProposal; AIOutputLCRDecision; CareAssertion; CareDeltaRun and reconciliation records"),
    ("/api/v1/care-continuity", "CareAssertion; EvidenceObservation; CareRecordRelationship; contradictions, questions, snapshots and revisions"),
    ("/api/v1/care-delta", "CareDeltaRun and persisted change/situation/source references"),
    ("/api/v1/uncertainty", "InformationGap; OpenQuestion; Contradiction and resolution history"),
    ("/api/v1/change", "Situation; change assessments and source-linked Delta records"),
    ("/api/v1/caregiver-", "CaregiverProfile; role, responsibility, observation, perspective, activity, communication and handoff records"),
    ("/api/v1/caregivers", "Caregiver identity and care relationship"),
    ("/api/v1/care-network", "CareNetworkRelationship; ResponsibilityGap; PerspectiveConflict; DuplicateAction"),
    ("/api/v1/care-network-state", "CareNetworkRelationship; CaregiverProfile; CaregiverResponsibility; PerspectiveConflict; ResponsibilityGap"),
    ("/api/v1/insights", "Insight and source-linked derived information"),
    ("/api/v1/corrections", "Correction records and append-only correction history"),
    ("/api/v1/observations", "Observation and measurement records with provenance"),
    ("/api/v1/care-windows", "CareWindow records and timing context"),
    ("/api/v1/locations", "Location records and location provenance"),
    ("/api/v1/transitions", "CareTransition records and transition history"),
    ("/api/v1/multi-caregiver-summary", "CaregiverProfile; CaregiverResponsibility; CaregiverPerspective; CareNetworkRelationship"),
    ("/api/v1/share-intake", "Care handoff share tokens, delivery and intake audit records"),
    ("/api/v1/appointments", "Appointment and linked evidence/outcome records"),
    ("/api/v1/appointment-workspaces", "AppointmentWorkspaceRecord; AppointmentWorkspaceRevision; proposals and linked evidence"),
    ("/api/v1/handoff-drafts", "HandoffDraft; immutable revisions; source snapshots and delivery records"),
    ("/api/v1/handoffs", "Care handoff and delivery/acceptance/acknowledgment records"),
    ("/api/v1/open-loops", "OpenLoop; linked actions, dependencies, outcome and verification history"),
    ("/api/v1/reminders", "Reminder; delivery receipts and notification records"),
    ("/api/v1/notifications", "Notification; push subscription and delivery receipt records"),
    ("/api/v1/registered-actions", "RegisteredAction; approval, execution, status and audit history"),
    ("/api/v1/safety", "SafetyAuditRecord; SafetyEvent; Escalation; policy and evaluation records"),
    ("/api/v1/causal", "Causal hypothesis/assessment records and evidence links"),
    ("/api/v1/temporal", "TemporalFact; TemporalRelationship; TemporalContradiction and reference-frame records"),
    ("/api/v1/persons", "Person and care-recipient identity"),
    ("/api/v1/reasoning", "Reasoning memory and derived analysis records"),
    ("/api/v1/learning-events", "LearningEvent and reviewed feedback records"),
    ("/api/v1/feedback", "LearningEvent and feedback records"),
    ("/api/v1/situation", "Situation and source-linked care understanding records"),
    ("/api/situation", "Situation and source-linked care understanding records"),
]

MODULE_CONSUMERS = {
    "app.main": ("internal", "Health and readiness operations", "backend/app/main.py"),
    "app.api.v1": ("frontend", "Core care-record and Daily Care API workflows", "src/app/workspace/daily-care/page.tsx; src/components/mvp-workspace/SituationResponsePanel.tsx"),
    "app.api.accounts": ("frontend", "Optional caregiver account and recovery", "src/api/client.ts"),
    "app.api.anonymous_sessions": ("frontend", "Anonymous session lifecycle", "src/api/client.ts"),
    "app.api.caregiver_access": ("frontend", "Caregiver invitations and permissions", "src/components/mvp-workspace/CaregiverAccessPanel.tsx"),
    "app.api.privacy_requests": ("frontend", "Caregiver privacy requests and reviewer operations", "src/app/workspace/settings/page.tsx; backend/app/api/privacy_requests.py"),
    "app.api.transparency": ("internal", "Read-only information stewardship evidence bundle", "backend/app/services/transparency_evidence.py"),
    "app.api.identity_security": ("frontend", "Session and device security settings", "src/app/workspace/settings/page.tsx"),
    "app.api.security_incidents": ("internal", "Security incident operations", "backend/app/api/security_incidents.py"),
    "app.api.caregiver_intelligence": ("frontend", "Caregiver network, responsibilities and perspectives", "src/components/mvp-workspace/CaregiverAccessPanel.tsx"),
    "app.api.safety": ("internal", "Safety validation, escalation and audit", "backend/app/api/safety.py"),
    "app.api.causal": ("internal", "Evidence-bounded causal hypothesis analysis", "backend/app/api/causal.py"),
    "app.api.change": ("frontend", "Progressive understanding and change review", "src/components/mvp-workspace/CareChangeHistoryPanel.tsx"),
    "app.api.collaboration": ("frontend", "AI Companion and collaboration; Community remains disabled", "src/components/workflows/AICompanion.tsx"),
    "app.api.companion_review": ("frontend", "AI Companion care-report review", "src/components/workflows/AICompanion.tsx"),
    "app.api.cuaf": ("frontend", "Caregiver Understanding & Authorization Framework", "src/components/workflows/AICompanion.tsx; CUAF permission settings API"),
    "app.api.daily_care_intelligence": ("frontend", "Daily Care intelligence", "src/app/workspace/daily-care/page.tsx"),
    "app.api.capture_review": ("frontend", "Daily Care analysis review", "src/components/workflows/CaptureAnalysisReview.tsx"),
    "app.api.document_extract": ("frontend", "Document upload and extraction", "src/app/workspace/documents/page.tsx"),
    "app.api.document_intelligence": ("frontend", "Document intelligence and review", "src/app/workspace/documents/page.tsx"),
    "app.api.document_lifecycle": ("frontend", "Document lifecycle, versioning and review history", "src/app/workspace/documents/page.tsx"),
    "app.api.handoff_drafts": ("frontend", "Care handoff drafting and sharing", "src/app/workspace/handoffs/page.tsx; src/components/workflows/CareHandoffSharing.tsx"),
    "app.api.handoffs": ("frontend", "Care handoff delivery and acknowledgment", "src/app/workspace/handoffs/page.tsx; src/components/workflows/CareHandoffSharing.tsx"),
    "app.api.open_loops": ("frontend", "Open Loops lifecycle", "src/app/workspace/open-loops/page.tsx"),
    "app.api.registered_actions": ("frontend", "Approved care action lifecycle", "src/app/workspace/open-loops/page.tsx"),
    "app.api.reminders": ("frontend", "Care reminders and delivery", "src/app/workspace/reminders/page.tsx"),
    "app.api.push_notifications": ("frontend", "Notifications and push subscriptions", "src/app/workspace/notifications/page.tsx"),
    "app.api.appointment_workspace": ("frontend", "Appointment preparation and outcome review", "src/app/workspace/appointments/page.tsx; src/components/workflows/AppointmentWorkspace.tsx"),
    "app.api.workspace_activity": ("frontend", "Caregiver-specific Today activity and visit boundary", "src/components/app-shell/TodayRecentActivity.tsx"),
    "app.api.care_continuity": ("frontend", "Canonical Living Care Record and retrieval", "src/components/mvp-workspace/LCRCurrentUnderstanding.tsx"),
    "app.api.care_delta": ("frontend", "Persisted change detection and LCR reconciliation", "src/components/mvp-workspace/CareChangeHistoryPanel.tsx"),
    "app.api.uncertainty": ("frontend", "Care Record gaps, questions and contradictions", "src/components/mvp-workspace/LCRCurrentUnderstanding.tsx"),
}

MODULE_PERSISTENCE = {
    "app.main": "No care-record persistence for health/readiness probes; situation and LCR routes are mapped by path",
    "app.api.v1": "Person; Caregiver; Evidence; CareEvent; Insight; Correction; Observation; Appointment; CareTransition; CareWindow; temporal fact/relationship records",
    "app.api.accounts": "CaregiverAccount and account recovery audit records",
    "app.api.anonymous_sessions": "AnonymousSession and identity audit records",
    "app.api.caregiver_access": "CaregiverAccessGrant; invitation and access audit records",
    "app.api.privacy_requests": "PrivacyRequest; PrivacyExport; privacy delivery and audit records",
    "app.api.transparency": "Read-only projection of Evidence, EvidenceUpload, CaptureAnalysis, CareAssertion, Correction, audit and privacy records; no writes",
    "app.api.identity_security": "AnonymousSession; device and identity audit records",
    "app.api.security_incidents": "Security incident records and audit events",
    "app.api.caregiver_intelligence": "CaregiverProfile; CaregiverRole; CaregiverResponsibility; CaregiverObservation; CaregiverPerspective; CaregiverActivity; CaregiverCommunication; CaregiverContext; CareNetworkRelationship; ResponsibilityGap; PerspectiveConflict; DuplicateAction; CaregiverHandoff",
    "app.api.safety": "SafetyAuditRecord; SafetyEvent; Escalation; policy and evaluation records",
    "app.api.causal": "Causal hypothesis/assessment records and evidence links",
    "app.api.change": "Situation; change assessments and source-linked Delta records",
    "app.api.collaboration": "ConversationSession; ConversationMessage; Qwen job/output and audit records",
    "app.api.companion_review": "AIOutputLCRProposal; AIOutputLCRDecision; CareAssertion; CareDeltaRun and reconciliation records",
    "app.api.cuaf": "CuafInteraction; CuafInterpretation; CuafClarification; CuafActionProposal; CuafAuthorization; CuafPermissionGrant; CuafExecutionRecord; append-only CuafAuditEvent",
    "app.api.daily_care_intelligence": "CareDeltaRun; daily intelligence and linked CareAssertion records",
    "app.api.capture_review": "CaptureAnalysis; CareAssertion; review decisions and reconciliation records",
    "app.api.document_extract": "Evidence and durable document metadata/blob storage",
    "app.api.document_intelligence": "CaptureAnalysis; document assertions/proposals and review decisions",
    "app.api.document_lifecycle": "Document version, review and audit history",
    "app.api.handoff_drafts": "HandoffDraft; immutable revisions; source snapshots and delivery records",
    "app.api.handoffs": "Care handoff and delivery/acceptance/acknowledgment records",
    "app.api.open_loops": "OpenLoop; linked actions, dependencies, outcome and verification history",
    "app.api.registered_actions": "RegisteredAction; approval, execution, status and audit history",
    "app.api.reminders": "Reminder; delivery receipts and notification records",
    "app.api.push_notifications": "Notification; push subscription and delivery receipt records",
    "app.api.appointment_workspace": "AppointmentWorkspaceRecord; AppointmentWorkspaceRevision; proposals and linked evidence",
    "app.api.workspace_activity": "CaregiverWorkspaceVisit; minimal caregiver-specific Today visit boundary",
    "app.api.care_continuity": "CareAssertion; EvidenceObservation; CareRecordRelationship; contradictions, questions, snapshots and revisions",
    "app.api.care_delta": "CareDeltaRun and persisted change/situation/source references",
    "app.api.uncertainty": "InformationGap; OpenQuestion; Contradiction and resolution history",
}

def _module_match(module: str, mappings: dict[str, Any]) -> Any:
    return mappings.get(module)


def _domain_match(path: str, mappings: list[tuple[str, Any]]) -> Any:
    for prefix, value in sorted(mappings, key=lambda item: len(item[0]), reverse=True):
        if path.startswith(prefix):
            return value
    return None


def _authentication_boundary_class(path: str, method: str) -> str:
    """Return the actual perimeter class; never infer operation permission from it."""
    if path in {"/health", "/ready"}:
        return "public_health_probe"
    if path == "/api/extract":
        return "legacy_handler_bearer"
    if path == "/api/v1/assistant/evaluate-production" and method == "POST":
        return "workflow_credential"
    if (
        path == "/api/v1/privacy/requests/reviewer/pending"
        or re.fullmatch(r"/api/v1/privacy/requests/[^/]+/(?:review|fulfil-export|fulfil-correction|fulfil-deletion)", path)
    ):
        return "privacy_reviewer_credential"
    if (path, method) in PUBLIC_V1_ENDPOINTS:
        return "explicit_public_allowlist"
    if path == "/api/v1/sessions/anonymous" and method == "POST":
        return "anonymous_session_bootstrap"
    if path == "/api/v1/share-intake" and method == "POST":
        return "share_token_bootstrap"
    if path == "/api/v1/share-intake" and method == "GET":
        return "share_token_read"
    if path.startswith("/api/v1/share-intake/") and method == "GET":
        return "share_token_read"
    if path.startswith("/api/v1/"):
        return "global_bearer_session_middleware"
    if path.startswith("/api/"):
        return "legacy_route_manual_boundary"
    return "non_api_route_manual_boundary"


def _authentication_exception_reason(path: str, method: str, boundary_class: str) -> str | None:
    reasons = {
        "public_health_probe": "Liveness/readiness only; must not disclose person, caregiver, document, conversation, or care-record data.",
        "legacy_handler_bearer": "Legacy document extraction endpoint validates its server-issued bearer session in the handler; retain until migration/removal is verified.",
        "workflow_credential": "Restricted production-evaluation workflow endpoint; requires its dedicated CI credential and live main-branch verification.",
        "privacy_reviewer_credential": "Separate privacy-reviewer credential boundary; reviewer identity is not a caregiver session.",
        "explicit_public_allowlist": "Explicit PUBLIC_V1_ENDPOINTS exception; route-specific abuse controls and any secondary credential checks remain required.",
        "anonymous_session_bootstrap": "Creates a new anonymous session; no pre-existing session can be required, but input and rate controls remain required.",
        "share_token_bootstrap": "Creates a scoped share-intake capability; token issuance and recipient scope must be validated.",
        "share_token_read": "Uses a narrowly scoped share token; token possession must not grant general caregiver or person access.",
    }
    return reasons.get(boundary_class)


def _authentication_disposition(path: str, method: str) -> str:
    if path in {"/health", "/ready"}:
        return "public health/readiness probe; no care-record access"
    if path == "/api/extract":
        return "server-issued bearer session validated by the document extraction handler"
    if path == "/api/v1/assistant/evaluate-production" and method == "POST":
        return "GitHub Actions bearer token plus live main-branch workflow verification"
    if (
        path == "/api/v1/privacy/requests/reviewer/pending"
        or re.fullmatch(r"/api/v1/privacy/requests/[^/]+/(?:review|fulfil-export|fulfil-correction|fulfil-deletion)", path)
    ):
        return "separate privacy reviewer credential"
    if (path, method) in PUBLIC_V1_ENDPOINTS:
        return "explicit public exception; route-specific credential checks still apply"
    if path == "/api/v1/sessions/anonymous" and method == "POST":
        return "anonymous session bootstrap"
    if path == "/api/v1/share-intake" and method == "POST":
        return "share-token bootstrap"
    if path.startswith("/api/v1/share-intake/") and method == "GET":
        return "share-token read"
    if path.startswith("/api/"):
        return "server-issued bearer session enforced by app middleware"
    return "inspect route dependencies and middleware explicitly"


_OPERATION_PERMISSION_HELPERS = {
    "require_caregiver_permission",
    "require_request_caregiver_permission",
    "require_operation_permission",
    "require_scoped_permission",
    "require_member_permission",
    "require_caregiver_access",
}


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _static_operation_authorization_scan(endpoint: Any) -> dict[str, Any]:
    """Find explicit permission-helper calls in the handler's local call graph.

    This is deliberately a review aid, not an authorization proof: dynamic
    dispatch, imported helpers, middleware, decorators and resource ownership
    checks cannot be certified by this bounded AST scan.
    """
    source_file = inspect.getsourcefile(endpoint)
    if not source_file:
        return {
            "status": "source_unavailable",
            "permission_helpers": [],
            "literal_permissions": [],
            "limitations": ["handler_source_file_unavailable"],
        }
    try:
        module_tree = ast.parse(Path(source_file).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeError):
        return {
            "status": "source_unavailable",
            "permission_helpers": [],
            "literal_permissions": [],
            "limitations": ["handler_module_could_not_be_parsed"],
        }

    definitions = {
        node.name: node
        for node in ast.walk(module_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    root_name = getattr(endpoint, "__name__", "")
    pending = [root_name] if root_name in definitions else []
    visited: set[str] = set()
    helper_calls: set[str] = set()
    literal_permissions: set[str] = set()
    dynamic_permissions: set[str] = set()

    while pending:
        function_name = pending.pop()
        if function_name in visited:
            continue
        visited.add(function_name)
        function_node = definitions.get(function_name)
        if function_node is None:
            continue
        for call in (node for node in ast.walk(function_node) if isinstance(node, ast.Call)):
            called = _call_name(call.func)
            if called in _OPERATION_PERMISSION_HELPERS:
                helper_calls.add(called)
                permission_index = {
                    "require_caregiver_permission": 3,
                    "require_request_caregiver_permission": 2,
                }.get(called)
                permission_node = (
                    call.args[permission_index]
                    if permission_index is not None and len(call.args) > permission_index
                    else next((kw.value for kw in call.keywords if kw.arg == "permission"), None)
                )
                if isinstance(permission_node, ast.Constant) and isinstance(permission_node.value, str):
                    literal_permissions.add(permission_node.value)
                else:
                    dynamic_permissions.add(called)
            elif called in definitions and called not in visited:
                pending.append(called)

    return {
        "status": "permission_helper_detected" if helper_calls else "no_explicit_permission_helper_detected",
        "permission_helpers": sorted(helper_calls),
        "literal_permissions": sorted(literal_permissions),
        "dynamic_or_indirect_permission_arguments": sorted(dynamic_permissions),
        "local_functions_inspected": sorted(visited),
        "limitations": [
            "static_indicator_only_not_authorization_proof",
            "imported_or_decorated_helpers_may_not_be_visible",
            "does_not_prove_resource_person_scope_or_transaction_safety",
            "runtime_and_adversarial_permission_tests_remain_required",
        ],
    }


def _registered_route_contexts():
    if iter_route_contexts is not None:
        yield from iter_route_contexts(app.routes)
        return
    yield from app.routes


def _dependency_names(dependant: Any) -> list[str]:
    """List declared FastAPI dependency callables without pretending middleware is a Depends."""
    names: list[str] = []
    visited: set[int] = set()

    def visit(node: Any) -> None:
        if node is None or id(node) in visited:
            return
        visited.add(id(node))
        call = getattr(node, "call", None)
        if call is not None:
            module = getattr(call, "__module__", type(call).__module__)
            qualified = getattr(call, "__qualname__", getattr(call, "__name__", type(call).__name__))
            label = f"{module}.{qualified}"
            if label not in names:
                names.append(label)
        for child in getattr(node, "dependencies", []) or []:
            visit(child)

    visit(dependant)
    return sorted(names)


def _schema_for_operation(operation: dict[str, Any]) -> dict[str, Any]:
    parameters = []
    for parameter in operation.get("parameters", []):
        parameters.append({
            "name": parameter.get("name"),
            "in": parameter.get("in"),
            "required": bool(parameter.get("required")),
            "schema": parameter.get("schema", {}),
        })
    request_body = operation.get("requestBody", {})
    request_content = request_body.get("content", {})
    request_schema = {
        media_type: details.get("schema", {})
        for media_type, details in request_content.items()
    }
    responses = {}
    for status, response in operation.get("responses", {}).items():
        responses[status] = {
            media_type: details.get("schema", {})
            for media_type, details in response.get("content", {}).items()
        }
    return {
        "operation_id": operation.get("operationId"),
        "summary": operation.get("summary"),
        "parameters": parameters,
        "request_body_required": bool(request_body.get("required")),
        "request_body": request_schema,
        "responses": responses,
        "openapi_security": operation.get("security", []),
    }


def _operation_action_class(method: str) -> str:
    """Describe HTTP verb semantics without guessing the handler's business intent."""
    return {
        "GET": "read",
        "POST": "create_or_command",
        "PUT": "replace_or_command",
        "PATCH": "update_or_command",
        "DELETE": "delete",
    }.get(method.upper(), "manual_method_review_required")


def _operation_action_candidates(method: str, path: str, operation: dict[str, Any] | None) -> dict[str, Any]:
    """Emit action candidates from route contract metadata, explicitly unverified."""
    method = method.upper()
    searchable = " ".join([
        path.lower(),
        str((operation or {}).get("operationId", "")).lower(),
        str((operation or {}).get("summary", "")).lower(),
        str((operation or {}).get("description", "")).lower(),
    ])
    candidates: set[str] = set()
    if method == "GET":
        candidates.add("read")
    elif method == "POST":
        candidates.add("create_or_command")
    elif method == "PUT":
        candidates.add("replace_or_command")
    elif method == "PATCH":
        candidates.add("update_or_command")
    elif method == "DELETE":
        candidates.add("delete")
    else:
        candidates.add("manual_method_review_required")

    keyword_actions = {
        "share": ("share",),
        "export": ("export", "download-export"),
        "binary_content": ("download", "file", "blob", "preview", "content", "extract"),
        "review_or_approval": ("review", "approve", "reject", "decision", "accept", "acknowledge"),
        "upload": ("upload", "attach"),
        "command_or_transition": ("complete", "execute", "revoke", "rotate", "refresh", "fulfil", "fulfill", "cancel"),
    }
    for action, markers in keyword_actions.items():
        if any(marker in searchable for marker in markers):
            candidates.add(action)
    return {
        "candidates": sorted(candidates),
        "source_fields": ["http_method", "path", "openapi_operation_id", "openapi_summary", "openapi_description"],
        "verified_business_action": False,
        "manual_handler_review_required": True,
        "limitations": [
            "route names and OpenAPI descriptions may be incomplete or stale",
            "one handler may perform multiple side effects or disclose multiple resource types",
            "binary_content candidate does not prove storage authorization or response streaming safety",
            "candidate labels do not establish SCAL permission or resource ownership",
        ],
    }


def _resource_family(path: str) -> str:
    """Conservative route-family label; this is not a resource ownership decision."""
    normalized = path.lower()
    families = (
        ("privacy", ("privacy", "export")),
        ("security_operations", ("security-incident", "security_incident")),
        ("document", ("document", "upload", "extract", "analysis")),
        ("conversation_or_ai", ("conversation", "companion", "assistant", "reasoning")),
        ("caregiver_access", ("caregiver-access", "caregiver", "care-network", "responsibility")),
        ("handoff_or_sharing", ("handoff", "share-intake", "sharing")),
        ("appointment", ("appointment",)),
        ("identity_or_session", ("session", "account", "identity", "device", "recovery", "person", "care-recipient")),
        ("care_record_or_evidence", ("care-continuity", "evidence", "lcr", "daily", "event", "observation", "correction", "insight", "situation")),
        ("safety", ("safety", "causal", "uncertainty", "change")),
        ("notification_or_reminder", ("notification", "reminder", "open-loop", "registered-action")),
        ("learning_or_feedback", ("learning", "feedback", "reasoning-memory")),
        ("audit_or_transparency", ("transparency", "audit")),
        ("utility_or_health", ("time", "parse-time", "health", "ready", "status")),
    )
    for family, markers in families:
        if any(marker in normalized for marker in markers):
            return family
    return "unclassified_resource_family_review_required"


def build_inventory() -> dict[str, Any]:
    openapi = app.openapi()
    paths = openapi.get("paths", {})
    entries = []
    duplicates: dict[str, list[str]] = defaultdict(list)

    for route_context in _registered_route_contexts():
        route = getattr(route_context, "route", route_context)
        if not isinstance(route, APIRoute):
            continue
        # RouteContext.path/methods/endpoint include every nested include prefix
        # and dependency context; route.path alone is only the leaf declaration.
        effective_path = getattr(route_context, "path", route.path)
        effective_methods = getattr(route_context, "methods", route.methods)
        effective_endpoint = getattr(route_context, "endpoint", route.endpoint)
        effective_dependant = getattr(route_context, "dependant", None) or route.dependant
        declared_dependencies = _dependency_names(effective_dependant)
        for method in sorted(effective_methods or []):
            method = method.upper()
            operation = paths.get(effective_path, {}).get(method.lower())
            key = f"{method} {effective_path}"
            duplicates[key].append(
                f"{effective_endpoint.__module__}.{effective_endpoint.__qualname__}"
            )
            consumer_domain = _domain_match(effective_path, CONSUMER_DOMAINS) or _module_match(
                effective_endpoint.__module__, MODULE_CONSUMERS
            )
            persistence_domain = _domain_match(effective_path, PERSISTENCE_DOMAINS) or _module_match(
                effective_endpoint.__module__, MODULE_PERSISTENCE
            )
            operation_scan = _static_operation_authorization_scan(effective_endpoint)
            entries.append({
                "endpoint": effective_path,
                "method": method,
                "operation_action_class": _operation_action_class(method),
                "action_review": _operation_action_candidates(method, effective_path, operation),
                "resource_family": _resource_family(effective_path),
                "authorization_review": {
                    "static_scan_status": operation_scan["status"],
                    "permission_helpers_detected": operation_scan["permission_helpers"],
                    "literal_permissions_detected": operation_scan["literal_permissions"],
                    "dynamic_permission_arguments": operation_scan["dynamic_or_indirect_permission_arguments"],
                    "manual_review_required": True,
                    "verified_authorized": False,
                    "limitations": operation_scan["limitations"],
                },
                "router_module": effective_endpoint.__module__,
                "handler": effective_endpoint.__qualname__,
                "route_name": getattr(route_context, "name", route.name),
                "registered": True,
                "include_in_schema": bool(getattr(route_context, "include_in_schema", route.include_in_schema)),
                "included_in_openapi": operation is not None,
                "contract": _schema_for_operation(operation) if operation else None,
                "authentication": {
                    "boundary_class": _authentication_boundary_class(effective_path, method),
                    "exception_reason": _authentication_exception_reason(
                        effective_path, method, _authentication_boundary_class(effective_path, method)
                    ),
                    "requires_operation_authorization_review": True,
                    "disposition": _authentication_disposition(effective_path, method),
                    "openapi_security": (operation or {}).get("security", []),
                    "declared_fastapi_dependencies": declared_dependencies,
                    "runtime_middleware": "app middleware is enforced independently of OpenAPI security declarations",
                },
                "operation_authorization_static_scan": operation_scan,
                "persistence": (
                    {
                        "domain_tables": persistence_domain,
                        "resolution": "domain-level table family; exact handler write set and transaction boundary still require verification",
                    }
                    if persistence_domain
                    else "REVIEW_REQUIRED: no persistence domain mapping"
                ),
                "consumer": (
                    {
                        "type": consumer_domain[0],
                        "workflow": consumer_domain[1],
                        "source": consumer_domain[2],
                        "resolution": "domain-prefix or owning-router mapping; exact callsite/handler verification still required",
                    }
                    if consumer_domain
                    else "REVIEW_REQUIRED: no consumer domain mapping"
                ),
                "disposition": (
                    "intentionally_unused"
                    if consumer_domain and consumer_domain[0] == "intentionally_unused"
                    else "frontend_product_workflow"
                    if consumer_domain and consumer_domain[0] == "frontend"
                    else "internal_service_or_operations"
                    if consumer_domain
                    else "REVIEW_REQUIRED"
                ),
                "status": (
                    "intentionally unused; reason documented; pending deprecation review"
                    if consumer_domain and consumer_domain[0] == "intentionally_unused"
                    else "registered; consumer and persistence domain mapped; end-to-end verification pending"
                    if consumer_domain and persistence_domain
                    else "registered; classification gap requires review"
                ),
                "verification": "runtime registration and OpenAPI contract cross-check only; workflow, persistence and authorization tests must be linked separately",
            })

    entries.sort(key=lambda item: (item["endpoint"], item["method"], item["handler"]))
    duplicate_routes = {
        key: handlers for key, handlers in duplicates.items() if len(handlers) > 1
    }
    return {
        "title": "SolenOS registered FastAPI route inventory",
        "source": (
            "runtime app.routes expanded with fastapi.routing.iter_route_contexts "
            "when available, cross-checked against app.openapi()"
        ),
        "route_tree_expansion": (
            "iter_route_contexts" if iter_route_contexts is not None else "legacy_flat_app_routes"
        ),
        "application": app.title,
        "version": app.version,
        "route_count": len(entries),
        "unique_method_path_count": len(duplicates),
        "duplicate_method_paths": duplicate_routes,
        "frontend_product_workflow_count": sum(
            route["disposition"] == "frontend_product_workflow" for route in entries
        ),
        "internal_service_or_operations_count": sum(
            route["disposition"] == "internal_service_or_operations" for route in entries
        ),
        "intentionally_unused_count": sum(
            route["disposition"] == "intentionally_unused" for route in entries
        ),
        "disposition_review_required_count": sum(
            route["disposition"] == "REVIEW_REQUIRED" for route in entries
        ),
        "consumer_review_required_count": sum(
            isinstance(route["consumer"], str) and route["consumer"].startswith("REVIEW_REQUIRED")
            for route in entries
        ),
        "persistence_review_required_count": sum(
            isinstance(route["persistence"], str) and route["persistence"].startswith("REVIEW_REQUIRED")
            for route in entries
        ),
        "registered_but_not_in_openapi_count": sum(
            not route["included_in_openapi"] for route in entries
        ),
        "operation_permission_helper_detected_count": sum(
            route["operation_authorization_static_scan"]["status"] == "permission_helper_detected"
            for route in entries
        ),
        "operation_permission_scan_unknown_count": sum(
            route["operation_authorization_static_scan"]["status"] == "source_unavailable"
            for route in entries
        ),
        "classification_policy": (
            "Unclassified entries are explicit work items; this export does not "
            "claim a frontend/internal consumer, persistence behavior, authorization "
            "or verification without source and runtime evidence."
        ),
        "routes": entries,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--markdown-output")
    args = parser.parse_args()
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    inventory = build_inventory()
    output.write_text(json.dumps(inventory, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    markdown_output = Path(args.markdown_output) if args.markdown_output else None
    if markdown_output:
        markdown_output.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            "# Runtime-registered SolenOS API endpoint inventory",
            "",
            f"Registered route-method entries: {inventory['route_count']}",
            f"Unique method/path pairs: {inventory['unique_method_path_count']}",
            f"Duplicate method/path registrations: {len(inventory['duplicate_method_paths'])}",
            f"Frontend product workflow dispositions: {inventory['frontend_product_workflow_count']}",
            f"Internal service/operations dispositions: {inventory['internal_service_or_operations_count']}",
            f"Intentionally unused routes: {inventory['intentionally_unused_count']}",
            f"Disposition review required: {inventory['disposition_review_required_count']}",
            f"Consumer mapping review required: {inventory['consumer_review_required_count']}",
            f"Persistence mapping review required: {inventory['persistence_review_required_count']}",
            f"Registered but excluded from OpenAPI: {inventory['registered_but_not_in_openapi_count']}",
            "",
            "Generated from FastAPI iter_route_contexts/app.routes and cross-checked against app.openapi(). Consumer and persistence entries are domain-level mappings; they do not prove exact handler write sets or end-to-end verification.",
            "",
            "| Method | Endpoint | Router module / handler | Authentication | Consumer | Consumer source | Persistence | Disposition | Status |",
            "|---|---|---|---|---|---|---|",
        ]
        for route in inventory["routes"]:
            consumer = route["consumer"]
            consumer_label = consumer.get("workflow", "REVIEW_REQUIRED") if isinstance(consumer, dict) else consumer
            consumer_source = consumer.get("source", "") if isinstance(consumer, dict) else ""
            persistence = route["persistence"]
            persistence_label = persistence.get("domain_tables", "REVIEW_REQUIRED") if isinstance(persistence, dict) else persistence
            values = [
                route["method"],
                route["endpoint"],
                route["router_module"] + "." + route["handler"],
                route["authentication"]["disposition"],
                str(consumer_label),
                str(consumer_source),
                str(persistence_label),
                route["disposition"],
                route["status"],
            ]
            rows.append("| " + " | ".join(value.replace("|", "\\|").replace("\n", " ") for value in values) + " |")
        markdown_output.write_text("\n".join(rows) + "\n", encoding="utf-8")
    print(
        f"Exported {inventory['route_count']} registered route-method entries "
        f"({inventory['unique_method_path_count']} unique method/path pairs) "
        f"to {output}"
    )
    print(
        "Endpoint disposition counts: "
        f"frontend={inventory['frontend_product_workflow_count']} "
        f"internal={inventory['internal_service_or_operations_count']} "
        f"review={inventory['disposition_review_required_count']} "
        f"consumer_review={inventory['consumer_review_required_count']} "
        f"persistence_review={inventory['persistence_review_required_count']} "
        f"not_in_openapi={inventory['registered_but_not_in_openapi_count']}"
    )
    if inventory["duplicate_method_paths"]:
        print("Duplicate method/path registrations:")
        for key, handlers in inventory["duplicate_method_paths"].items():
            print(f"  {key}: {', '.join(handlers)}")


if __name__ == "__main__":
    main()
