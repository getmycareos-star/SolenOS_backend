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
- `backend/app/services/qwen_system_prompt.py` applies the shared SolenOS operating contract inside the Qwen gateway.
- `backend/app/services/qwen_specialized_prompts.py` activates workflow-specific prompt responsibilities.
- `backend/app/api/collaboration.py` imports Qwen gateway functions and previously called `qwen_chat` directly from its Companion inference helper.
- The Companion route still constructs substantial workflow/context instructions itself. Communication policy and context preparation are therefore not yet fully separated from the route.
- Other AI workflows also call `qwen_chat` directly, including Delta Engine and handoff draft generation. This is an inference dependency inventory, not proof that every such workflow belongs in the Companion provider selector.

### Identity and policy assets already owned by SolenOS

- The repository contains SolenOS identity, personality, information-stewardship, and Companion identity-constitution assets.
- These assets express product-owned rules, but their runtime assembly is coupled to Qwen-named prompt/gateway modules. The ownership is conceptually SolenOS; the execution boundary is not yet provider-neutral.

### Providers and channels

- Before this increment, the inspected Companion inference helper called the Qwen gateway directly.
- The new `backend/app/services/conversation_provider.py` introduces a provider protocol, request/response contracts, capability declarations, a registry, and fail-closed selection.
- Qwen is the only registered adapter. Anthropic and OpenAI adapters do not yet exist. Selecting an unregistered provider returns a controlled 503 and does not silently fall back to Qwen.
- The inspected backend tree did not establish speech-to-text, text-to-speech, streaming audio, or a shared voice conversation channel. `person_voice.py` is a care-recipient identity/voice-of-the-person domain workflow, not evidence of audio I/O support.

## 3. SolenOS-owned responsibility map — current versus outstanding

| Responsibility | Current owner/evidence | Assessment |
|---|---|---|
| Identity and access | Authenticated request scope, caregiver permissions, membership/session revalidation | Existing backend enforcement; broader resource/action audit remains separate |
| LCR authority | Canonical LCR projection and separately governed proposal/review paths | Existing boundary; ordinary chat is not an LCR writer |
| Product identity and behavioural rules | SolenOS identity/personality/stewardship assets assembled by Qwen-named prompt services | SolenOS-owned content, provider-coupled execution |
| Provider selection | New provider registry and capability contract | Partial; Qwen adapter only |
| Dialogue lifecycle | Large `companion_message` route | Not yet extracted into a central orchestrator |
| Intent and next-action policy | Route heuristics, retrieval logic, prompt instructions, and deterministic answer paths | Distributed; no complete central dialogue manager demonstrated |
| Context compilation | Inline Companion retrieval/context assembly plus unified LCR retrieval | Bounded and source-aware in parts; not yet a standalone auditable compiler contract |
| Persistent dialogue state | ConversationSession, ConversationMessage, turn lease | History persists; pending topics/clarifications/resolution state are not first-class |
| Response validation | Existing grounding, provenance, response and safety checks in Companion flow | Existing checks; not yet a provider-neutral validation pipeline |
| Voice/channel independence | No verified audio channel in inspected backend tree | Not implemented/verified |
| Provider substitution | Capability contract and no-fallback registry | Not yet possible; only Qwen is registered |

## 4. First implementation increment

Commit `84ec2c1c79e49415a35ff1f84b6a4596bf151f84` introduced:

- `backend/app/services/conversation_provider.py`
- `backend/tests/test_conversation_provider_contract.py`
- Companion routing through `complete_conversation_request(ModelRequest(...))` in `backend/app/api/collaboration.py`.

Follow-up commits `3161b464f779ce3f2677548faf82c14ae272c049` and `06a1ae3ffaf16b803fa65d88507d9af8397d20b7` preserve gateway-owned inference configuration/audit failure handling and update the corresponding adapter test. Commits `36a6184677e042944878356370234d6e4561450e`, `7e4db7abcda7f7da458a18f12aeb61909b80e37f`, and `bff2e97ee5bdbdc3c49644842d620f3e5624ec7f` preserve the established Companion inference injection seam and distinguish JSON-schema capability requirements.

The provider boundary deliberately delegates Qwen transport to the existing audited gateway. It does not yet replace the gateway's Qwen-specific prompt assembly, audit schema, or inference runtime.

## 5. Verification status

- Five provider-contract tests were added.
- No local pytest, Ruff, PostgreSQL integration, or live Qwen execution is claimed from this source-inspection session.
- GitHub Actions runs triggered by the initial provider-boundary commit were observed queued at the time of inspection; no passing result was available.
- No Railway deployment was initiated.

## 6. Material gaps before the assignment's acceptance standard

1. Implement and register Anthropic and OpenAI adapters with provider-specific authentication, request/response mapping, timeout/error normalization, usage metadata, and capability discovery.
2. Move inference audit receipts to a provider-neutral contract without weakening the existing fail-closed audit guarantees.
3. Move SolenOS identity, behavioural policy, and specialist workflow contracts out of Qwen-named runtime ownership while retaining backward compatibility for non-Companion Qwen workflows.
4. Extract the Companion turn lifecycle from the API route into a SolenOS-owned orchestrator with explicit identity, state, context, intent, reasoning, response, validation, persistence, and channel contracts.
5. Establish a durable dialogue-state model for pending clarifications, unresolved topics, summaries, and resolution history. Conversation text must remain non-authoritative care information.
6. Extract and test an evidence-aware context compiler with explicit source coverage, provenance, contradiction, correction, access, and truncation metadata.
7. Establish deterministic dialogue management and response planning that can answer, clarify once, preserve uncertainty, or abstain without delegating the decision wholesale to a model.
8. Add provider-neutral text and voice channel adapters only when real STT/TTS or streaming capabilities and their interruption/transcription semantics are implemented.
9. Add provider-substitution and adversarial conversation regressions for identity isolation, corrections, conflicting caregiver reports, long gaps, unknown history, malformed output, provider outage, and unsupported medical conclusions.
10. Run focused tests and the applicable main-branch backend/PostgreSQL/benchmark workflows on the exact resulting commit. No synthetic test result should be represented as clinical validation.

## 7. Acceptance statement

SolenOS now has an initial provider contract at the Companion inference boundary, but **SolenOS is not yet genuinely model-independent**. The current runtime remains Qwen-only. Dialogue lifecycle, state, prompt composition, and context preparation remain partly distributed. Claude/GPT substitution, voice parity, and the full evaluation suite remain outstanding.
