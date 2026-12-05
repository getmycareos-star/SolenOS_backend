# SolenOS Confidentiality & Authorization Layer (SCAL)

SCAL centralizes the backend authorization decision for caregiver resource operations. It reuses the existing anonymous-session, caregiver-access-grant and invitation models; it does not create a parallel identity or membership system.

## Existing security foundations observed on main
- Anonymous sessions persist only a digest of the opaque bearer token and include expiry/revocation.
- Caregiver access grants are unique per person/caregiver and persist role, scope, status, revocation and operation permissions.
- Recipient-bound caregiver invitations already exist.
- API perimeter middleware verifies a live bearer session and active membership before protected /api/v1 handlers.
- Existing identity/device, recovery, privacy-request and audit components remain in place.
- The legacy /api/extract document extractor independently verifies the bearer digest and live view_documents grant because it is outside the /api/v1 middleware perimeter.

## SCAL enforcement now present
- Closed permission catalog; unknown permission keys deny.
- Central policy evaluator validates membership state, revocation, scope and explicit permission values.
- documents_only is a hard ceiling and cannot inherit LCR, conversation, handoff or care-management permissions.
- Membership administration is a named SCAL permission and requires both full-record scope and the persisted primary-role/member-management attributes. Relationship labels and a generic family role do not qualify.
- Primary administrator elevation for existing care-record permissions follows the persisted primary-role and member-management attributes already used by the existing product.
- Malformed permission JSON denies.
- Existing require_caregiver_permission call sites use this evaluator.
- Every operation that passes through require_caregiver_permission records a minimal allow or deny decision in PostgreSQL through an independent transaction. If an allow decision cannot be durably recorded, the operation fails with 503; a denied operation remains denied even if denial telemetry is unavailable.
- The assignable-member directory requires the explicit manage_responsibilities capability in addition to full-record scope.
- The decision table stores no care content, document bytes, bearer secrets or model prompts.

## Known perimeter design
The global /api/v1 middleware proves bearer-session and active-membership scope. It does not replace operation-level checks. Route-specific handlers must still enforce the exact capability for their resource and operation. The legacy extractor has a separate explicit handler boundary.

## Explicitly not claimed complete
This is an incremental enforcement foundation, not proof that all routes and data pathways are fully covered. Remaining release gates:
- Exhaustive route-to-permission mapping including background jobs, object storage, exports and generated artifacts.
- PostgreSQL RLS with a non-owner, non-BYPASSRLS application role and transaction-local tenant context.
- Step-up authentication for exports, membership changes and device revocation.
- Session-family rotation and global logout after compromise.
- Professional identity verification and professional-specific grants.
- PostgreSQL integration and adversarial tests against actual runtime roles and schema.
- Full review of all direct database retrieval paths and all calls into Qwen context construction.

No model prompt is an authorization boundary. Qwen must receive only backend-authorized context; AI remains propose-only and the LCR remains the source of truth.

### Data-subject request exception

SCAL grants every active membership the narrow `manage_own_privacy_requests` capability. It permits a caregiver to submit and read only their own privacy-request metadata, regardless of care-record scope. It does not permit access to the care record itself. Full privacy exports remain protected by `view_lcr`; a `documents_only` member cannot download a full-record export.
