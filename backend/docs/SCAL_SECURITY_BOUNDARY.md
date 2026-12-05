# SolenOS Confidentiality & Authorization Layer (SCAL)

SCAL centralizes the backend authorization decision for caregiver operations. It reuses the existing anonymous-session, caregiver-access-grant and invitation models; it does not create a parallel identity or membership system.

## Existing security foundations observed on main
- Anonymous sessions persist only a digest of the opaque bearer token and include expiry/revocation.
- Caregiver access grants are unique per person/caregiver and persist role, scope, status, revocation and operation permissions.
- Recipient-bound caregiver invitations already exist.
- API perimeter middleware already verifies the live session and scoped membership.
- Existing identity/device, recovery, privacy-request and audit components remain in place.

## SCAL changes in this commit
- Closed permission catalog; unknown permission keys deny.
- Central policy evaluator validates membership state, revocation, scope and explicit permission.
- documents_only is a hard ceiling and cannot inherit LCR, conversation, handoff or care-management access.
- Primary authority requires both persisted role=primary and can_manage_members=true.
- Malformed permission JSON denies.
- Existing require_caregiver_permission call sites use this evaluator.
- Denials persist minimal metadata to PostgreSQL using an independent session. The event table has a PostgreSQL trigger rejecting UPDATE and DELETE.

## Not claimed complete
This is an initial central-policy slice, not proof that all routes are covered. Still required before a security release:
- Exhaustive route-to-permission mapping including background jobs, object storage, exports and generated artifacts.
- PostgreSQL RLS with a non-owner, non-BYPASSRLS application role and transaction-local tenant context.
- Step-up authentication for exports, membership changes and device revocation.
- Session-family rotation and global logout after compromise.
- Allow-and-deny event telemetry with tamper-evident chaining.
- Professional identity verification and professional-specific grants.
- PostgreSQL integration and adversarial tests against actual runtime roles and schema.

No model prompt is an authorization boundary. Qwen must receive only backend-authorized context; AI remains propose-only and LCR remains the source of truth.
