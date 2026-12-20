# SolenOS Communication Architecture Audit and Implementation Log — 2026-12-16 to 2026-12-20

## Status and evidence boundary

Status: **Initial implementation increment committed; provider independence and the full communication architecture are not complete.**

Repository: `getmycareos-star/SolenOS_backend`, branch `main`.

This audit is based on source inspection of the backend tree and the repository's existing 2026-12-15 system-wide coherence audit. It does not claim local test execution, PostgreSQL integration execution, live provider substitution, production verification, or voice-channel verification.

## 1. Existing request and persistence path

- Companion HTTP entry point: `backend/app/api/collaboration.py`, `POST /conversation/message`, currently implemented by `companion_message`.
- The route performs bearer-session scope resolution, checks `view_conversations` and `view_lcr`, determines document visibility, validates the selected person against the authenticated scope, and revalidates membership/session before persistence and replay.
- Context retrieval is composed in the Companion route through `build_unified_lcr_context`, which in turn composes the canonical `build_lcr_context` projection. The route also assembles caregiver adaptation, responsibilities, open loops, handoffs, appointments, evidence, document extraction, and recent conversational context.
- Prior dialogue is retrieved from `ConversationMessage` rows scoped to the same person and authenticated caregiver. The query-history window admits up to 32 caregiver-authored turns; up to 24 prior turns can contribute topic terms to referential follow-up retrieval. The cross-session retrieval lane pages through relevance-ranked PostgreSQL results in stable offset windows (96-message retrieval windows, up to 20 pages for broad-history scans), with caregiver-authored messages ranked independently from assistant turns. Broad care-journey retrieval now includes dialogue in the same bounded multi-page scan as canonical LCR sources. Companion prompt assembly separately selects up to 24 caregiver-authored excerpts under a 2,700-character family budget, deduplicates repeated submissions within the same session, and soft-caps any one session at three excerpts before filling remaining slots. When no reliable lexical relevance signal exists, the prompt selector samples across the retrieved timeline instead of selecting only the newest dialogue.
- Historical dialogue search uses a PostgreSQL English full-text GIN index, curated care-language expansions, database-side relevance ranking carried into prompt selection, and complete candidate counts without materializing every match in Python. Broad-history pages reuse the exact same caregiver-authored query, request-time snapshot, and stable rank order; they merge unique message IDs, preserve active-session exclusion on every page, and retain a bounded page ceiling. Prompt coverage now carries candidate/returned counts, scan completeness, `has_more`, and page-limit state; when retrieval or prompt selection is partial, the model is explicitly told not to infer that an unshown event or topic was absent. The active session is excluded from the cross-session result lane; the latest active or recently resolved topic pointer from another authorized session can resolve a vague follow-up, subject to the existing 30-day expiry; resolved topics remain explicitly historical.
- Companion prompt assembly now places cross-session caregiver dialogue in a dedicated historical-context digest (up to 24 messages within a 2,700-character budget). The longitudinal care projection passes up to 18 historical evidence rows through its prompt compactor, rather than six. Person's Voice retrieval and prompt rendering retain up to 16 attributed expressions/records rather than the six-expression summary cap; Person's Voice is promoted ahead of optional dialogue for explicit wishes/preferences requests, and both paths disclose when prompt-character budgets omit additional records.
- Retrieval coverage reports candidate counts, returned counts, candidate-scan completeness, page offsets/continuation state, cross-session archive completeness, prompt truncation, and how many dialogue messages actually survived the final prompt budget. Dialogue remains conversational context only and is never promoted to LCR evidence.
- Durable conversation storage is `ConversationSession` and `ConversationMessage` in `backend/app/models/collaboration.py`. `CompanionTurnLease` coordinates concurrent turns. `ConversationSession.dialogue_state_json` stores bounded, versioned dialogue state separate from the LCR: active topic pointer/status/timestamps, bounded topic history, pending clarification pointer/status, pending question IDs, and last-turn intent/decision metadata. It does not duplicate caregiver text or become care evidence.
- Ordinary Companion messages remain conversation history. They do not directly become LCR facts. Separately governed proposals and caregiver review routes own any promotion path.

## 2. Current model dependency inventory

### Confirmed Qwen-specific dependencies

- `backend/app/services/qwen_gateway.py` owns Ollama configuration, Qwen model validation, native Ollama request/response translation, queueing, timeout/resource bounds, inference audit receipts, and Qwen-specific response handling.
- Shared identity, personality, information-stewardship, and specialist instructions now live in `solenos_communication_contract.py` and `solenos_workflow_instructions.py`. The old Qwen-named modules are compatibility re-exports only.
- The Qwen gateway applies these SolenOS-owned contracts for Qwen requests; the central orchestrator applies the same contracts to OpenAI and Anthropic requests.
- `backend/app/api/collaboration.py` no longer calls a Qwen-named chat function for Companion inference. It resolves the selected provider and delegates bounded inference to `conversation_inference.py` and `conversation_orchestrator.py`.
- `conversation_lifecycle.py` now owns authenticated scope authorization, active-session resolution/creation, post-queue scope revalidation, session-scoped dialogue loading, and transactional staging of the user/assistant pair plus dialogue state. The API route still owns the large use-case composition: retrieval, safety routing, claim provenance, final authorization rechecks, idempotent replay handling, and the final transaction commit boundary. Full lifecycle extraction is incomplete.
- Other AI workflows also call `qwen_chat` directly, including Delta Engine and handoff draft generation. This is an inference dependency inventory, not proof that every such workflow belongs in the Companion provider selector.

### Identity and policy assets already owned by SolenOS

- The repository contains SolenOS identity, personality, information-stewardship, and Companion identity-constitution assets.
- These assets express product-owned rules and now have SolenOS-named runtime modules. Provider-specific transport remains separate from policy assembly.

### Providers and channels

- Before this increment, the inspected Companion inference helper called the Qwen gateway directly.
- `backend/app/services/conversation_provider.py` now provides provider-neutral request/response contracts, explicit capability manifests, a registry, and fail-closed selection.
- Qwen, OpenAI, and Anthropic synchronous text adapters are registered. OpenAI supports JSON-object mode but not JSON Schema in this adapter. Anthropic currently advertises no guaranteed structured-output, tool, streaming, vision, or audio capabilities. All adapters fail closed when required capabilities are absent; no silent fallback occurs.
- Provider selection is controlled by `SOLENOS_CONVERSATION_PROVIDER`; credentials/model names are provider-specific environment settings. The selected provider is carried into persisted response metadata.
- Text Companion turns pass through `conversation_inference.py` and `conversation_orchestrator.py`; the route retains retrieval, safety, grounding/provenance, and commit ownership.
- The frontend has browser Web Speech input/output modules, but the voice conversation UI remains deliberately unmounted under ADR-018. The voice controller now submits recognized speech to the same authenticated `/api/v1/conversation/message` endpoint and speaks the exact returned `reply`, retaining the returned conversation session ID across turns. This creates a shared reasoning/dialogue path when voice is enabled; it does not prove live voice parity or make voice an enabled product surface. There is no server-side STT, hosted TTS, audio streaming, interruption-safe streaming, or transcription-confidence contract.

## 3. SolenOS-owned responsibility map — current versus outstanding

| Responsibility | Current owner/evidence | Assessment |
|---|---|---|
| Identity and access | Authenticated request scope, caregiver permissions, membership/session revalidation | Existing backend enforcement; broader resource/action audit remains separate |
| LCR authority | Canonical LCR projection and separately governed proposal/review paths | Existing boundary; ordinary chat is not an LCR writer |
| Product identity and behavioural rules | SolenOS identity/personality/stewardship assets assembled by Qwen-named prompt services | SolenOS-owned content, provider-coupled execution |
| Provider selection | Provider registry, explicit capability manifests, Qwen/OpenAI/Anthropic adapters | Implemented for synchronous text completion; no streaming/tool/audio adapters |
| Dialogue lifecycle | `conversation_orchestrator.py`, `conversation_dialogue_manager.py`, `conversation_lifecycle.py`, and `conversation_inference.py` divide intent/policy, durable state, authenticated session/persistence, and provider invocation | Core sub-responsibilities extracted; full Companion use-case composition remains in the large API route |
| Intent and next-action policy | Route heuristics, retrieval logic, prompt instructions, and deterministic answer paths | Distributed; no complete central dialogue manager demonstrated |
| Context compilation | `conversation_context_compiler.py` packs whole evidence lines and emits a hash-only selection manifest | Implemented at final model-context assembly; upstream source selection remains in route/retrieval services |
| Persistent dialogue state | ConversationSession dialogue-state JSON plus message IDs and turn lease | Versioned topic history, explicit switch/closure, pending clarification pointer, response-received/superseded/resolved transitions, and scoped question retrieval are implemented; question detection is deterministic heuristic and expiry/long-gap policy remains incomplete |
| Response validation | `conversation_response_validator.py` validates provider envelope, bounded content, and requested JSON structure; existing route checks still own claim grounding/provenance/safety | Provider-neutral format validation added; factual grounding and clinical safety remain separate route/service gates |
| Voice/channel independence | Browser Web Speech controller in frontend; same Companion HTTP endpoint after transcription | Shared dialogue/response path is wired in the dormant voice controller; browser execution, UX, error/interruption behavior, and end-to-end parity are not yet verified; hosted audio adapters are absent |
| Provider substitution | Qwen, OpenAI, and Anthropic adapters behind a no-fallback registry | Adapter-level substitution and mocked route tests exist; live provider parity, credentialed failure modes, and actual provider behaviour remain unverified |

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

## 7. Cross-session memory implementation increment — 2026-12-20

The retrieval path has been expanded without changing the Living Care Record authority boundary:

- `unified_lcr_retrieval.py` now retrieves up to 48 messages and keeps a separate caregiver-only lane. Assistant turns cannot displace caregiver messages. Relevant history is ranked before recent filler.
- PostgreSQL performs indexed full-text candidate search and relevance ordering. Candidate counts are computed separately, so the application loads only the bounded top candidates while still reporting whether additional matches exist. This is lexical retrieval with curated care-language expansions, not embedding-based semantic search; an unmatched paraphrase can still be missed.
- Search terms include deterministic care-language variants (for example, appetite/meal/lunch, mobility/walking, falls/slipping, hydration/drinking). Match-centered excerpts preserve a relevant phrase even when it occurs late in a long caregiver message.
- The Companion route carries up to 24 prior caregiver turns into referential query construction, and vague follow-ups can reuse an active or recently resolved topic pointer from another same-person/same-caregiver session; active pointers are carried into the new session's durable dialogue state, while resolved topics remain historical. Expired topics are not reused.
- The model receives a compact, explicit historical-dialogue digest. Prior dialogue is labelled as historical context, not current instructions, care evidence, or an LCR record. Its message count is recorded after prompt-budget selection; dialogue message IDs are excluded from LCR provenance references.
- Longitudinal care understanding now preserves up to 18 historical report candidates through the phase-four context builder. The final prompt renderer presents multiple dated reports instead of serializing the entire list into a 220-character field.
- Regression coverage has been added for query windows beyond eight turns, prompt inclusion beyond six messages, long-message match excerpts, full-text stemming, active-session exclusion, stale cross-session topic expiry, relevance ranking, and non-evidentiary treatment.

Verification is not yet complete: the source changes are on `main`, but the GitHub Actions and PostgreSQL migration runs must pass before this increment can be called verified. No Railway deployment was performed.

## 8. Material gaps before the assignment's acceptance standard

1. Execute the new provider and orchestration tests on main; fix failures before enabling provider selection in production.
2. Run PostgreSQL migration validation for `20261216_03_conversation_dialogue_state` and exercise turn persistence, idempotent replay, and RLS/session isolation.
3. Complete extraction of the Companion lifecycle from the 14k-line API module into explicit SolenOS orchestration services without duplicating retrieval or safety logic.
4. Remove remaining Qwen-named workflow-catalog dependencies from SolenOS instruction routing where safe; preserve legacy imports while ensuring the policy source remains SolenOS-owned.
5. Further harden pending clarification lifecycle: current detection of an assistant clarification uses a conservative trailing-question-mark signal, not semantic proof. Replace this heuristic with an explicit backend-controlled clarification action before production reliance. Add expiry/long-gap policies and adversarial topic-switch coverage.
6. Extend context compiler tests for contradictory records, corrections, permission changes, and long-gap topic retrieval.
7. Extend provider-neutral output validation to the complete response lifecycle, and implement durable provider-neutral inference receipts; current telemetry remains structured logging plus response metadata, not a dedicated append-only inference ledger.
8. Run actual provider substitution against configured Qwen/OpenAI/Anthropic endpoints, including outage, timeout, malformed envelope, refusal, and content-boundary cases; mocked transport tests are not live provider validation.
9. Finish voice enablement only after explicit product-surface review: the dormant browser voice controller now sends transcripts to the same Companion endpoint and speaks the exact returned answer. Still required are browser-level end-to-end tests, transcription-error/low-confidence handling, interruption and cancel semantics, accessible visible transcript review/correction, speech-delivery receipts, and a decision on enabling the currently disabled UI. Do not claim production text/voice parity yet.
10. Complete the adversarial evaluation matrix and verify it on the exact final main commit. No synthetic test result should be represented as clinical validation.

## 9. Acceptance statement

SolenOS now has registered Qwen, OpenAI, and Anthropic text adapters, a provider-neutral inference runner, a normalized response validator, durable dialogue state, and extracted session/persistence helpers. **SolenOS is not yet proven behaviourally model-independent.** Live provider substitution and completed CI results are outstanding; the large route still owns substantial use-case composition; voice uses the same backend path in a dormant browser controller but is not an enabled or end-to-end verified product channel.


## 10. Follow-up implementation increment — 2026-12-17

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


## 11. Further work — 2026-12-17

- The actual lifecycle boundary is `conversation_lifecycle.py`. It stages the user message, assistant response, and dialogue-state JSON in the same database transaction; the route retains commit/rollback after disconnect, access-recheck, and idempotency gates.
- Clarification persistence no longer treats every assistant response ending in `?` as a pending clarification. `is_essential_clarification_question` recognizes direct information-seeking openers and excludes common conversational closers such as “Does that help?” This remains a heuristic, not a model-provided typed action; ambiguous phrasings may be missed or misclassified.
- Caregiver-facing identity was aligned across the greeting path and SolenOS identity constitution: introduce the feature as “the Care Assistant,” not “SolenOS Companion.” A regression test checks the intended greeting and internal-name rejection boundary.
- The dormant frontend voice controller now calls the same authenticated Companion message endpoint as typed chat, preserves the returned conversation session ID, and speaks the exact returned answer instead of using a separate `/api/situation` reasoning pipeline. This is shared backend dialogue/response parity by construction, not a live voice feature or verified browser end-to-end result.
- Backend and frontend GitHub Actions runs were observed queued during this work. No local test suite, browser test, PostgreSQL migration execution, or live Qwen/Claude/GPT call is claimed.

## 12. Follow-up implementation — 2026-12-17 (supersedes earlier gap descriptions where stated)

### Lifecycle extraction now in code

POST /api/v1/conversation/message now delegates these lifecycle responsibilities to conversation_lifecycle.py:

- Bearer-session revalidation.
- Authenticated scope authorization and session resolution.
- Turn idempotency lock-key creation.
- PostgreSQL turn-lease acquisition and release.
- Lease ownership fencing before persistence.
- Scoped dialogue-state loading.
- User/assistant pair and dialogue-state staging.
- Disconnect check, commit, and row refresh.

conversation_dialogue_manager.py owns topic transitions, pending clarification state, topic history, and idle expiry. conversation_inference.py and conversation_orchestrator.py own bounded provider-neutral inference, provider selection, policy application, and response-envelope validation.

This is a material extraction, but it is not the full requested extraction. The large companion_message handler still owns substantial retrieval/context composition, safety routing, claim grounding, response repair/fallback, final authorization rechecks, idempotent replay response construction, and some error handling. Do not describe the route as thin or the extraction as complete.

### Dialogue lifecycle changes

- Persistent dialogue state now has a 30-day idle policy for active topics and pending clarifications. An abandoned topic is marked expired in bounded topic history; the current topic pointer is cleared. A pending clarification is marked expired, not deleted from conversation history.
- A pending clarification with a missing or malformed asked_at timestamp expires safely instead of remaining active indefinitely.
- A caregiver answer to a pending clarification refreshes the active topic's last-seen timestamp.
- Explicit topic-switch recognition includes common phrases such as “by the way,” “on a separate note,” and “let's move on.” A topic switch supersedes the previous active topic and pending question.
- Clarification persistence is gated by the backend dialogue decision and a conservative question recognizer. The recognizer handles a short preamble before the question and excludes common conversational closers. It is still a heuristic; a typed backend-owned clarification action remains an acceptance gap.
- Regression tests have been added for stale state, malformed timestamps, topic expiry, clarification replies, natural topic switching, and essential-question recognition. They are committed but not confirmed passing.

### Provider-independent response validation

- Unsupported JSON Schema constraints such as pattern, format, oneOf, and other unenforced keywords are rejected rather than ignored.
- Constraints are also rejected when incompatible with the declared JSON type (for example, minimum on a string or minLength on an object).
- Regression tests cover unsupported constraints, malformed required fields, contradictory limits, incompatible type/constraint pairs, and valid supported schemas.
- A mocked provider-contract test now exercises the shared SolenOS identity/response-validation path for Qwen, OpenAI, and Anthropic adapters. This proves shared orchestration structure under mocks; it does not prove that the three live models produce equivalent behaviour.

### Caregiver-facing language and voice path

- Runtime identity answers, first-time greeting instructions, and the identity constitution now use “the Care Assistant from SolenOS.”
- The compact communication contract now reasserts plain-language, privacy, uncertainty, and no-silent-write rules after workflow-specific instructions.
- The identity/access answer guidance has been rewritten in everyday language. Caregiver-facing replies must not expose LCR, API, database, schema, provider, retrieval, or persistence terminology.
- Text and voice input now share the same backend message endpoint and lifecycle. build_input_channel_note applies only speech-recognition uncertainty guidance to voice input; it does not create a separate reasoning path.
- The frontend voice controller remains deliberately unmounted under ADR-018. Browser voice UX, visible transcript review/correction, interruption/cancel handling, accessibility, and end-to-end parity remain unverified. Backend channel parity must not be described as a launched voice product.

### Verification and remaining acceptance gates

- New tests cover lifecycle lease ownership, bearer-session revalidation, commit/disconnect behaviour, text/voice input policy, provider contract parity under mocks, response schema hardening, natural identity language, and dialogue expiry/topic switching.
- GitHub Actions backend validation, backend tests, and PostgreSQL migration validation were observed queued. No passing result is available yet.
- Migration 20261216_03_conversation_dialogue_state remains unvalidated against a running PostgreSQL database in this work.
- No live Qwen, Claude, or GPT provider calls were made. Live parity, timeout/outage behaviour, malformed provider envelopes, refusals, and model-specific drift remain unverified.
- No local pytest/Ruff run, browser end-to-end run, production deployment, or clinical validation is claimed.


- Deterministic caregiver identity and privacy answers have been extracted from collaboration.py into conversation_identity.py. The route delegates those questions to a provider-independent service; regression tests now import the service directly.
- Response-schema validation also rejects numeric bounds that overflow the validator's finite-number check, with a dedicated regression case.

- Persisted-response replay authorization now runs through conversation_lifecycle.py. It rechecks active membership, conversation/LCR/document permissions, the exact saved assistant message, current source availability, and the live bearer session before replay. The route supplies source-resolution callbacks because the source registry still belongs to the retrieval/history layer.


## 13. Companion response intelligence and enforceable caregiver adaptation — 2026-12-20

The Companion route now resolves a provider-neutral response strategy from the current turn's deterministic interaction mode/signals and the existing evidence-separated caregiver-understanding projection. The strategy consumes only caregiver-selected response preferences, explicit capacity reports, and explicit information/confidence needs. It does not infer capacity from product activity, silence, or usage patterns.

The strategy applies bounded generation budgets:
- A selected short-response preference caps ordinary responses without deleting source attribution or safety content.
- An expanded preference increases only eligible long-form explanation/history workflows; it does not pad simple factual answers.
- A current pause or low-capacity signal overrides an expanded preference for that turn.
- Critical-safety budgets remain unbounded by generic word ceilings and cannot be reduced by caregiver presentation preferences.
- Reduced interaction density constrains follow-up questions, sentence count, list density, and optional next steps.
- Information-support needs change explanation posture without being classified as inability to cope.

The selected strategy is carried in the provider-neutral dialogue policy envelope and added to the model instruction. Deterministic output checks enforce question-count and list-density limits on the generated answer, repair candidates, and final composed response before persistence. A candidate that still violates the contract is not saved. The strategy does not authorize LCR writes.

New unit tests and Quality Engine mappings cover preference selection, pause precedence, critical-safety immutability, information-need handling, output-format enforcement, and envelope serialization. GitHub Actions results must be checked before describing these tests as passing; no live-provider behavioural parity is implied by deterministic unit coverage.


### Deterministic sentence and pause enforcement addendum — 2026-12-20

The response strategy now carries the turn classifier's sentence limit into generation and post-generation validation. Low-capacity turns are bounded to two sentences where the interaction classifier supplies that limit; the validator avoids splitting common honorifics and abbreviations. An explicit pause is stricter: the final response cannot reopen a checklist, reminder, schedule, plan, or task workflow, and it remains subject to the no-question/no-list and sentence constraints. Violating candidates are rejected before the response is persisted; the route does not silently truncate or rewrite caregiver-facing content.

The prompt sections for dialogue control and response intelligence are separated with actual newline characters. The Quality Engine now maps the sentence-budget and pause-autonomy regressions to the adaptation and Companion grounding contracts.

This remains deterministic policy coverage, not evidence that every provider follows the policy without repair. GitHub Actions and live provider parity remain unverified until their runs complete.


### Live-route pause-policy regression — 2026-12-20

A route-level regression now drives the Companion endpoint with a generated answer that attempts to reopen a paused workflow, then verifies that the backend rejects it, asks for a repair, and only accepts a compliant response. The test also checks the actual model prompt carries the pause mode, zero-question budget, sentence cap, and no-forced-workflow instruction, and that the accepted response is not written to the LCR.


### Critical-safety precedence regression — 2026-12-20

A mixed emergency + low-capacity/pause turn now resolves to the critical-safety response contract. Short-answer preferences, reduced list density, sentence caps, and no-workflow presentation constraints cannot suppress necessary emergency actions or escalation guidance. The response strategy renders an explicit safety-precedence instruction and omits generic sentence/list/optional-step ceilings in this state. A regression test covers the combined-signal case.


### Live-route low-capacity sentence-budget regression — 2026-12-20

A second endpoint-level regression now proves that a three-sentence generated response on an explicit low-capacity turn is rejected and repaired to the two-sentence limit before persistence. This exercises the actual Companion route and prompt assembly rather than only the response-policy helper.


### Mixed emergency / pause / overwhelm route regression — 2026-12-20

A route-level regression now verifies that an explicit life-threatening emergency takes precedence when the same turn also contains caregiver overwhelm and a request to pause. The Companion must use its deterministic emergency response, make no model-inference call, and avoid writing the conversation to the LCR. This prevents pause or reduced-load presentation policy from suppressing emergency escalation.


### Provider-neutral response strategy verification — 2026-12-20

The existing provider-substitution integration tests for OpenAI and Anthropic now assert that the same backend-resolved response strategy reaches each provider's system prompt. They also assert the policy remains response metadata—not care evidence—and retain the existing no-Qwen-dependency and no-LCR-write checks. This proves prompt delivery across these provider adapters in the test harness; it does not prove live model adherence or behavioural parity.
