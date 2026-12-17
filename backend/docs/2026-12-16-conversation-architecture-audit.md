# SolenOS Communication Architecture Audit — 2026-12-16

## Status and evidence boundary

Status: **Initial implementation increment committed; provider independence and the full communication architecture are not complete.**

Repository: `getmycareos-star/SolenOS_backend`, branch `main`.

This audit is based on source inspection of the backend tree and the repository's existing 2026-12-15 system-wide coherence audit. It does not claim local test execution, PostgreSQL integration execution, live provider substitution, production verification, or voice-channel verification.

## 1. Existing request and persistence path

- Companion HTTP entry point: `backend/app/api/collaboration.py`, `POST /conversation/message`, currently implemented by `companion_message`.
- The route performs bearer-session scope resolution, checks `view_conversations` and `view_lcr`, determines document visibility, validates the selected person against the authenticated scope, and revalidates membership/session before persistence and replay.
- Context retrieval is composed in the Companion route through `build_unified_lcr_context`, which in turn composes the canonical `build_lcr_context` projection. The route also assembles caregiver adaptation, responsibilities, open loops, handoffs, appointments, evidence, document extraction, and recent conversational context.
- Prior dialogue is retrieved from `ConversationMessage` rows scoped to the same person and authenticated caregiver. The current query window is bounded to the most recent eight user messages in the inspected path.
- Durable conversation storage is `ConversationSession` and `ConversationMessage` in `backend/app/models/collaboration.py`. `CompanionTurnLease` coordinates concurrent turns. The inspected session model does not provide a first-class durable representation for pending clarifications, unresolved conversational topics, dialogue summaries, or per-topic resolution state.
- Ordinary Companion messages remain conversation history. They do not directly become LCR facts. Separately governed proposals and caregiver review routes own any promotion path.

## 2. Current model dependency inventory

### Confirmed Qwen-specific dependencies

- `backend/app/services/qwen_gateway.py` owns Ollama configuration, Qwen model validation, native Ollama request/response translation, queueing, timeout/resource bounds, inference audit receipts, and Qwen-specific response handling.
- Shared identity, personality, information-stewardship, and specialist instructions now live in `solenos_communication_contract.py` and `solenos_workflow_instructions.py`. The old Qwen-named modules are compatibility re-exports only.
- The Qwen gateway applies these SolenOS-owned contracts for Qwen requests; the central orchestrator applies the same contracts to OpenAI and Anthropic requests.
- `backend/app/api/collaboration.py` imports Qwen gateway functions and previously called `qwen_chat` directly from its Companion inference helper.
- The Companion route still owns identity/access checks, retrieval composition, safety routing, claim provenance, and the final persistence transaction. Dialogue state loading, policy-envelope construction, and state persistence have moved into `conversation_dialogue_manager.py`; the entire end-to-end lifecycle has not yet been extracted.
- Other AI workflows also call `qwen_chat` directly, including Delta Engine and handoff draft generation. This is an inference dependency inventory, not proof that every such workflow belongs in the Companion provider selector.

### Identity and policy assets already owned by SolenOS

- The repository contains SolenOS identity, personality, information-stewardship, and Companion identity-constitution assets.
- These assets express product-owned rules and now have SolenOS-named runtime modules. Provider-specific transport remains separate from policy assembly.

### Providers and channels

- Before this increment, the inspected Companion inference helper called the Qwen gateway directly.
- `backend/app/services/conversation_provider.py` now provides provider-neutral request/response contracts, explicit capability manifests, a registry, and fail-closed selection.
- Qwen, OpenAI, and Anthropic adapters are registered. OpenAI supports JSON-object mode but not JSON Schema in this adapter. Anthropic currently advertises no guaranteed structured-output, tool, streaming, vision, or audio capabilities. All three adapters reject unsupported tool-result turns; no silent fallback occurs.
- Provider selection is controlled by `SOLENOS_CONVERSATION_PROVIDER`; credentials/model names are provider-specific environment settings.
- Text Companion turns now pass through `conversation_orchestrator.py`. The API route retains significant retrieval, safety, response-validation, and persistence responsibilities; this is not yet a fully extracted end-to-end orchestrator.
- The backend still does not establish speech-to-text, text-to-speech, streaming audio, interruption handling, transcription confidence, or a shared voice conversation channel. `person_voice.py` is a care-recipient identity/voice-of-the-person domain workflow, not evidence of audio I/O support. No fake voice adapter has been added.

## 3. SolenOS-owned responsibility map — current versus outstanding

| Responsibility | Current owner/evidence | Assessment |
|---|---|---|
| Identity and access | Authenticated request scope, caregiver permissions, membership/session revalidation | Existing backend enforcement; broader resource/action audit remains separate |
| LCR authority | Canonical LCR projection and separately governed proposal/review paths | Existing boundary; ordinary chat is not an LCR writer |
| Product identity and behavioural rules | SolenOS identity/personality/stewardship assets assembled by Qwen-named prompt services | SolenOS-owned content, provider-coupled execution |
| Provider selection | Provider registry, explicit capability manifests, Qwen/OpenAI/Anthropic adapters | Implemented for synchronous text completion; no streaming/tool/audio adapters |
| Dialogue lifecycle | `conversation_orchestrator.py` plus `conversation_dialogue_manager.py` own intent classification, dialogue posture, persistent topics/clarifications, provider invocation, and state transitions | Improved but partial; API route still owns access, retrieval, safety, provenance, response flow, and transaction boundaries |
| Intent and next-action policy | Route heuristics, retrieval logic, prompt instructions, and deterministic answer paths | Distributed; no complete central dialogue manager demonstrated |
| Context compilation | `conversation_context_compiler.py` packs whole evidence lines and emits a hash-only selection manifest | Implemented at final model-context assembly; upstream source selection remains in route/retrieval services |
| Persistent dialogue state | ConversationSession dialogue-state JSON plus message IDs and turn lease | Active-topic pointer and last deterministic turn state persist; unresolved-topic lifecycle and pending-question resolution remain incomplete |
| Response validation | `conversation_response_validator.py` validates provider envelope, bounded content, and requested JSON structure; existing route checks still own claim grounding/provenance/safety | Provider-neutral format validation added; factual grounding and clinical safety remain separate route/service gates |
| Voice/channel independence | No verified audio channel in inspected backend tree | Not implemented; requires real STT/TTS adapters and channel tests |
| Provider substitution | Capability contract and no-fallback registry | Not yet possible; only Qwen is registered |

## 4. First implementation increment

Commit `84ec2c1c79e49415a35ff1f84b6a4596bf151f84` introduced:

- `backend/app/services/conversation_provider.py`
- `backend/tests/test_conversation_provider_contract.py`
- Companion routing through `complete_conversation_request(ModelRequest(...))` in `backend/app/api/collaboration.py`.

Follow-up commits `3161b464f779ce3f2677548faf82c14ae272c049` and `06a1ae3ffaf16b803fa65d88507d9af8397d20b7` preserve gateway-owned inference configuration/audit failure handling and update the corresponding adapter test. Commits `36a6184677e042944878356370234d6e4561450e`, `7e4db7abcda7f7da458a18f12aeb61909b80e37f`, and `bff2e97ee5bdbdc3c49644842d620f3e5624ec7f` preserve the established Companion inference injection seam and distinguish JSON-schema capability requirements.

The provider boundary deliberately delegates Qwen transport to the existing audited gateway. It does not yet replace the gateway's Qwen-specific prompt assembly, audit schema, or inference runtime.

## 5. Verification status

- Provider adapter, capability, dialogue-policy, dialogue-state, and context-compiler regression tests have been added (including mocked HTTP transport tests for OpenAI and Anthropic).
- A PostgreSQL Companion route regression now selects OpenAI, asserts the SolenOS policy reaches the provider, proves the route does not resolve Qwen configuration, and verifies the turn does not create an LCR assertion. This uses a mocked model response, not a live OpenAI call.
- No local pytest or Ruff execution is claimed. GitHub Actions runs for the current main commits were observed queued, not completed; no passing result is available.
- PostgreSQL migration validation and live provider substitution remain unverified. No real Anthropic/OpenAI credentials were used and no live API call was made.
- No Railway deployment was initiated.

## 6. Additional implementation since the initial audit

- `backend/app/services/conversation_provider.py`: Qwen, OpenAI, and Anthropic synchronous text adapters; normalized transport errors; explicit capabilities; model identity; provider capability discovery.
- `backend/app/services/conversation_orchestrator.py`: deterministic intent classification, conflict-aware dialogue decisions, provider resolution/capability validation, normalized model results, provider-neutral inference telemetry, and calls into the dedicated dialogue manager and output validator.
- `backend/app/services/conversation_dialogue_manager.py`: owns versioned durable dialogue state, active-topic lifecycle, explicit topic switching/closure, pending clarification pointers, response-received/superseded/resolved transitions, session-scoped retrieval of the prior assistant question, provider-neutral dialogue policy envelopes, and transaction-staged state persistence. Legacy v1 JSON state is normalized into v2 without a new database column.
- `backend/app/services/conversation_inference.py`: owns Companion inference time budgets, queue deadlines, provider-neutral execution through the orchestrator, and inference-stage telemetry. `collaboration.py` retains only a narrow legacy injection seam for route tests and selects the provider/model through the SolenOS registry.
- `backend/app/services/conversation_response_validator.py`: checks provider response text bounds, structured JSON syntax, duplicate keys, non-standard numeric constants, nesting/node limits, declared JSON schema types/required fields/enums/size limits, and fails closed with a user-safe error. It does not claim factual or clinical validation.
- `backend/app/services/conversation_context_compiler.py`: whole-line evidence packing, retrieval coverage preservation, deterministic truncation notice, and SHA-256 line-selection manifest.
- `backend/app/services/solenos_communication_contract.py`, `solenos_workflow_instructions.py`, and `solenos_workflows.py`: moved the shared identity/authority/personality contract, specialist routing, and workflow identifier catalog under SolenOS-owned module names. Legacy Qwen-named modules now re-export compatibility symbols. The orchestrator applies the same SolenOS identity and specialist contracts to OpenAI/Anthropic; the Qwen gateway applies those same modules on the Qwen path.
- `backend/app/models/collaboration.py` and `backend/alembic/versions/20261216_03_conversation_dialogue_state.py`: durable session-scoped dialogue pointers and last-turn policy state, separate from the LCR.
- `backend/app/api/collaboration.py`: Companion routes through the orchestrator, uses provider-neutral request budgets, pins old active-topic messages for referential follow-ups, compiles bounded evidence context, and persists provider/dialogue/context metadata atomically with the response.
- `backend/alembic/env.py`: registers the collaboration model for migration metadata.
- Qwen-specific non-Companion extraction and specialist workflows retain the existing Qwen gateway rather than inheriting Companion provider selection.

## 7. Material gaps before the assignment's acceptance standard

1. Execute the new provider and orchestration tests on main; fix failures before enabling provider selection in production.
2. Run PostgreSQL migration validation for `20261216_03_conversation_dialogue_state` and exercise turn persistence, idempotent replay, and RLS/session isolation.
3. Complete extraction of the Companion lifecycle from the 14k-line API module into explicit SolenOS orchestration services without duplicating retrieval or safety logic.
4. Remove remaining Qwen-named workflow-catalog dependencies from SolenOS instruction routing where safe; preserve legacy imports while ensuring the policy source remains SolenOS-owned.
5. Further harden pending clarification lifecycle: current detection of an assistant clarification uses a conservative trailing-question-mark signal, not semantic proof. Replace this heuristic with an explicit backend-controlled clarification action before production reliance. Add expiry/long-gap policies and adversarial topic-switch coverage.
6. Extend context compiler tests for contradictory records, corrections, permission changes, and long-gap topic retrieval.
7. Extend provider-neutral output validation to the complete response lifecycle, and implement durable provider-neutral inference receipts; current telemetry remains structured logging plus response metadata, not a dedicated append-only inference ledger.
8. Add actual provider substitution tests against configured Qwen/OpenAI/Anthropic endpoints, including outage and malformed-response cases; mocked transport tests are not live provider validation.
9. Implement real voice/STT/TTS channels with the same SolenOS dialogue manager, interruption handling, transcription uncertainty, and response delivery receipts. This remains unimplemented; do not claim text/voice parity.
10. Complete the adversarial evaluation matrix and verify it on the exact final main commit. No synthetic test result should be represented as clinical validation.

## 8. Acceptance statement

SolenOS now has registered Qwen, OpenAI, and Anthropic text adapters and a SolenOS-owned orchestration boundary. **SolenOS is not yet proven genuinely model-independent.** Live provider substitution and CI tests have not completed; dialogue lifecycle and policy assets remain partly distributed; pending-question resolution and voice parity are incomplete.


## 9. Follow-up implementation increment — 2026-12-17

- conversation_dialogue_manager.py now owns persistent topic and clarification state; collaboration.py delegates state loading, prompt-envelope construction, and transactional state staging to it.
- State schema v2 retains the active topic pointer, topic status and timestamps, a bounded topic history, pending caregiver-question IDs, and a pending clarification pointer to the assistant message. It stores message IDs and state metadata, not duplicated caregiver text or LCR facts.
- Explicit topic-switch and topic-closure language is recognized deterministically. A new distinct topic supersedes the previous topic; an explicit closure marks it resolved. A follow-up after a resolved topic starts a fresh topic.
- A pending clarification is loaded only from the same authenticated conversation/person/caregiver scope. The exact previous assistant question is supplied to the next turn so SolenOS can avoid asking it again. A caregiver response is marked as received; topic changes supersede it.
- Clarification creation currently uses an assistant reply ending in a question mark as a conservative pointer signal. This is not semantic proof that the question was essential or answered; an explicit backend-owned clarification action is still required.
- conversation_response_validator.py and regression tests were added. The validator checks output envelope identity in the orchestrator, output bounds, JSON syntax, duplicate keys, non-standard numbers, complexity limits, and supported JSON Schema constraints. It does not establish factual truth or clinical safety.
- The global SolenOS communication contract now explicitly requires natural, plain American English and bans internal implementation language in caregiver-facing replies.
- New tests cover provider-output validation, topic switching, topic closure, clarification pointer persistence, and natural-language requirements. These tests have been committed but are not yet confirmed passing.
- The current GitHub Actions runs for backend validation and PostgreSQL migration validation were queued at the time of this update. No local test execution, live provider call, live Qwen/Claude/GPT behavioural parity, PostgreSQL migration execution, or voice-channel verification is claimed.


### Additional extraction — provider-neutral inference runner

- The bounded Companion model-call deadline, queue budget, provider invocation, and inference-stage telemetry have moved from collaboration.py into conversation_inference.py.
- The route now delegates inference to the shared runner and supplies only its narrow test injection seam. The runner calls execute_conversation_turn; it no longer depends on a Qwen-named adapter.
- The route still selects the configured provider/model and still owns the surrounding retrieval, safety, grounding, and persistence work. This is another extraction increment, not completion of the full route refactor.
