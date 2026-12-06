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
- Primary membership administrators receive only the separate `manage_members` capability. Every care-data permission remains an explicit persisted grant; primary role and member-management flags do not elevate LCR, document, conversation, handoff or correction access.
- Malformed permission JSON denies.
- Existing require_caregiver_permission call sites use this evaluator.
- Every operation that passes through require_caregiver_permission records a minimal allow or deny decision in PostgreSQL through an independent transaction. If an allow decision cannot be durably recorded, the operation fails with 503; a denied operation remains denied even if denial telemetry is unavailable.
- The assignable-member directory requires the explicit manage_responsibilities capability in addition to full-record scope.
- The decision table stores no care content, document bytes, bearer secrets or model prompts.

## Known perimeter design
The global /api/v1 middleware proves bearer-session and active-membership scope. It does not replace operation-level checks. Route-specific handlers must still enforce the exact capability for their resource and operation. The legacy extractor has a separate explicit handler boundary.

### Asynchronous disclosure revalidation

- Reminder delivery re-evaluates the assigned recipient's current SCAL permission immediately before creating an in-app notification. An active membership row alone is insufficient; assigned reminders require `complete_assigned_reminders`, while creator-owned reminders require `manage_reminders`.
- Open-loop due notifications re-evaluate `complete_assigned_reminders` for the responsible caregiver before creating or updating a notification. A stale caregiver assignment does not preserve notification access after revocation or permission narrowing.
- These worker checks are fail-closed: denied or unavailable authorization does not create the notification. The underlying reminder/open loop remains persisted and is not silently reassigned.
- SCAL decision audit identity columns are widened to 255 characters to accommodate existing non-UUID identity keys. The authorization decision primary key remains UUID-sized. Audit persistence remains fail-closed.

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


## Expanded security enforcement matrix

This matrix is an implementation and verification ledger, not a declaration that the controls are complete. A middleware session check or a detected helper call is not sufficient evidence that every object query is correctly scoped.

| Surface | Existing evidence on current main | Required proof before marking complete | Current status |
|---|---|---|---|
| HTTP route perimeter | `/api/v1` bearer-session middleware; explicit public endpoint list; separate reviewer credential path | Inventory every mounted method/path, every bypass and legacy route; test path, query, body and child-resource IDs | Partial |
| Operation authorization | Central SCAL catalog/evaluator and compatibility facade | Map each operation to the least-privilege permission; verify the exact loaded object belongs to the authorized care space | Partial |
| Anonymous sessions | Token digest storage, expiry, revocation, refresh rotation and lifecycle audit | Replay, concurrent refresh, device revocation, recovery and stale-session tests on PostgreSQL | Partial |
| Database isolation | Person-scoped ORM query patterns and PostgreSQL integration tests | RLS policies, FORCE RLS where justified, non-owner/non-BYPASSRLS runtime role, transaction-local context and pool-reuse tests | Not established |
| Companion/Qwen | Session-scoped context builders and durable Qwen job records | Trace all workflows, retrieval, conversation history, caches, summaries and proposal acceptance; test cross-person adversarial inputs | Partial |
| Documents/OCR | Document lifecycle, binary storage, extraction and page provenance paths | Independently verify upload, metadata, bytes, OCR, extraction, temporary files, sharing, deletion and foreign resource IDs | Partial |
| Background jobs | Qwen worker and recovery loops | Revalidate session, membership, permission and source ownership at claim, execution and commit; reject stale jobs after revocation | Not established |
| Caches/derived data | LCR, document and Companion derived-context paths | Enumerate every cache/embedding/summary/export and inherit source scope and revocation semantics | Not established |
| Appointments/handoffs | Draft/review workflows and evidence-linked records | Verify sender permission, recipient identity and active grant at both draft and delivery time | Partial |
| Notifications | In-app notification models and preferences | Prove payloads/previews/read receipts never disclose content to an unauthorized recipient | Not established |
| Export/deletion | Privacy request workflows and export-expiry worker | Step-up authorization, download revalidation, complete derived-data deletion, and backup-retention evidence | Partial |
| Audit/monitoring | Append-only audit structures and SCAL decision records | Prove DB privilege separation, alerting, retention, redaction and failure behavior | Partial |
| API/infrastructure | Body-size limits, CORS allowlist, validation and safe error boundary | Rate limiting, SSRF review, dependency audit, security headers, secret rotation and production configuration review | Partial |

### Route inventory requirements

The next route inventory must be generated from the mounted FastAPI application, not from a hand-maintained list of router files. It must include method, resolved path, handler, dependency chain, detected authorization helper, person/caregiver scope evidence and explicit public-boundary classification. It must label all rows as requiring human review: static analysis cannot prove query correctness or indirect-path safety.

Every route must be tested for:
- missing, expired and revoked bearer sessions;
- inactive/revoked membership and documents-only scope;
- a caller-supplied person/caregiver ID that conflicts with server identity;
- foreign child-resource IDs for every applicable resource type;
- authorization changes concurrent with reads/writes;
- generic denial responses that do not reveal foreign resource existence.

Workers, caches, model context builders, object storage, exports and notifications must be separately inventoried; they are not covered by an HTTP route table.

### Session refresh race control

The refresh handler now revalidates the presented bearer digest inside the transaction while holding a row lock on the session. This is required because middleware authentication occurs before the refresh handler's transaction: a concurrent refresh may rotate the token after middleware has authenticated the request. The handler must reject the stale digest rather than rotate the session a second time. PostgreSQL row-lock behavior remains subject to the current-main CI result; SQLite does not establish this concurrency property.

### Release gate

Security completion requires a reviewed route and indirect-path inventory, PostgreSQL runtime-role/RLS evidence or an explicit documented exception, adversarial cross-care-space tests, successful exact-SHA CI, and independent review. No production deployment is authorized by this work.


### PostgreSQL transaction identity context

After a successful SCAL decision, the permission facade sets `app.current_person_id` and `app.current_caregiver_id` using PostgreSQL `set_config(..., true)`. The values are transaction-local and clear automatically when the transaction ends. This is groundwork for RLS policies, not RLS enforcement: no protected table is considered isolated until a migration installs and verifies its policy and the runtime database role is proven subject to RLS.


## Least-privilege correction: primary membership authority

Primary caregiver membership administration is not blanket authority over care data. The SCAL evaluator must require explicit persisted permissions for every care-data operation, including LCR, conversations, documents, observations, handoffs and corrections. The primary role plus `can_manage_members` grants only the separate `manage_members` capability. A primary caregiver with an empty permission list must therefore be denied `view_lcr` and `view_documents`. This prevents an administrative role attribute from silently escalating into unrestricted access.

## PostgreSQL posture evidence (read-only)

`backend/scripts/postgres_security_posture.py` now reports:
- authenticated and effective role flags, including superuser, BYPASSRLS, CREATEROLE, CREATEDB and replication;
- inherited privileged-role memberships, database/schema creation rights and ownership across all application tables;
- table-level SELECT/INSERT/UPDATE/DELETE/TRUNCATE/TRIGGER privileges;
- SCAL ledger mutation privileges and executable SECURITY DEFINER functions;
- every tenant table, RLS enabled/forced state, and attached policies.

It does not enable RLS, alter roles, grant privileges or modify application data. CI runs it against disposable PostgreSQL; the privileged CI identity is not production evidence. The production `/ready` response now includes a boolean-only runtime-role certification computed from the actual connection used by the backend. The read-only production verification workflow requires that certification to be restricted. It also requires a separately configured `SOLENOS_MIGRATION_DATABASE_URL`; Alembic prefers that identity while the application continues to use `DATABASE_URL`. The migration URL falls back to `DATABASE_URL` only for backward compatibility, and that fallback does not certify role separation.

The Railway service configuration observed on 5 December 2026 exposes `DATABASE_URL` but not `SOLENOS_MIGRATION_DATABASE_URL`. Therefore migration/runtime identity separation is not established. The actual runtime role's flags, memberships and grants have not yet been queried through the live application connection. The production role gate must remain blocked until the separate migration identity is provisioned and the deployed read-only verification reports `restricted`.

**Current limitation:** the report is evidence collection, not RLS implementation. No care table should be switched to FORCE ROW LEVEL SECURITY until its access paths, worker identities, migration ownership, transaction-local identity setup and cross-care-space tests have been reviewed. A policy that exists but is bypassed by the runtime role is not a security boundary.


## Request-bound PostgreSQL tenant context

- The request database dependency independently resolves the bearer token digest and active caregiver membership on its own SQLAlchemy session before binding `app.current_person_id` and `app.current_caregiver_id`.
- The request-bound identity is stored in SQLAlchemy `Session.info`; an `after_begin` hook reapplies it with transaction-local `set_config(..., true)` after every commit/rollback boundary.
- A request-bound SQLAlchemy session cannot switch to another person/caregiver identity through a later permission check. A mismatch is denied and audited before the membership lookup.
- The authorization bootstrap tables (`anonymous_sessions` and `caregiver_access_grants`) must remain readable before tenant context is established. They are not protected by the proposed tenant RLS migration yet; their route/service access must remain explicitly reviewed.
- Background sessions that are not bound to an HTTP bearer request acquire context only through successful SCAL permission checks. Long-running workers must use one care-record scope per unit of work or explicitly clear session identity before processing another care record.
- `backend/scripts/mounted_route_authorization_inventory.py` enumerates actual mounted FastAPI routes, HTTP methods, handlers and dependency call graphs. Its output deliberately marks every route for human review; source markers are not proof of correct authorization.

This is transaction-context plumbing, not RLS enforcement. The RLS migration remains blocked until the complete table inventory, bootstrap exclusions, worker context lifecycle, and actual runtime-role privileges are verified. No claim of database-enforced tenant isolation is made.

## SCAL audit ledger mutation boundary

The SCAL ledger rejects row-level UPDATE and ordinary DELETE and statement-level TRUNCATE through database triggers. A DELETE is permitted only when the same transaction has the `solenos.privacy_erasure = 'on'` local setting, which the independently reviewed privacy-erasure service sets only after approval, second-reviewer, backup-expiry and legal-hold checks. UPDATE remains forbidden even in that transaction; TRUNCATE remains forbidden. The PostgreSQL document-lifecycle integration test exercises approved erasure of the ledger alongside the care record. This is stronger than an application convention, but it is not tamper-proof against a PostgreSQL superuser, table owner able to disable triggers, or migration administrator. Production separation still requires a runtime role without ownership, superuser, BYPASSRLS, DDL, trigger-disable or audit-ledger mutation privileges, with a separately controlled migration role. Until those grants are verified on the actual Railway database, describe the ledger as database-trigger-protected—not immutable against privileged operators.


### SCAL privacy-erasure exception

The append-only authorization ledger is personal data because it stores care-recipient and caregiver identifiers. It must not make an independently approved deletion impossible. Migration `20261205_10_scal_privacy_erasure` replaces the row trigger so ordinary UPDATE/DELETE remain blocked, but DELETE is allowed only while the active PostgreSQL transaction carries `SET LOCAL solenos.privacy_erasure = 'on'`. The existing fulfilment service sets this flag only after its approval, independent second-review, backup-expiry and legal-hold checks. The exception is transaction-local and cannot be used to UPDATE ledger rows; the statement-level TRUNCATE guard remains active. The custom GUC is a workflow guard, not a cryptographic proof of reviewer approval against arbitrary SQL executed as the application role. Runtime-role privilege separation, parameterized SQL and injection resistance remain mandatory; the trigger must not be described as tamper-proof against a compromised application principal.

The significance-assessment review ledger follows the same narrow erasure contract. Migration `20261206_01_sig_review_events` blocks row UPDATE, ordinary DELETE and statement-level TRUNCATE. It permits DELETE only under the transaction-local erasure setting so the generic person-scoped privacy fulfilment path can remove the review history before deleting the person identity. The PostgreSQL review integration suite verifies direct SQL mutation SQLSTATEs, verifies that the erasure setting does not permit TRUNCATE, and exercises the approved deletion workflow against a synthetic care record. This does not upgrade the custom GUC into a cryptographic authorization boundary.

The last recorded CI posture snapshot (5 December 2026) discovered 197 tables with a `person_id` column and zero RLS policies. Its database identity was the disposable CI `postgres` superuser/BYPASSRLS role and table owner. This is evidence that CI currently does not certify production RLS; it is not evidence about the Railway runtime role. Actual Railway role identity and privileges remain unverified.
