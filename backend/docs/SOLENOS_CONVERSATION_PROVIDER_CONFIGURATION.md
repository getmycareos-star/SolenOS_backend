# SolenOS Companion provider configuration

Companion provider selection is controlled by SolenOS. Set `SOLENOS_CONVERSATION_PROVIDER` to one of:

- `qwen` (default): existing Ollama/Qwen gateway.
- `openai`: OpenAI Chat Completions adapter.
- `anthropic`: Anthropic Messages adapter.

There is no automatic provider fallback. An unknown, unconfigured, unavailable, or capability-incompatible provider fails closed and the Companion route may use only its existing source-grounded deterministic fallback.

The SolenOS-owned identity, personality, information-stewardship, and workflow-specialist instructions are applied before every provider call. The Qwen gateway and hosted adapters use the same SolenOS policy modules; provider adapters do not define a separate product personality.

## Qwen

Required runtime configuration remains owned by the existing Qwen gateway, including its Ollama base URL and model settings. The adapter delegates inference and inference-failure receipts to that gateway.

## OpenAI

Required:
- `OPENAI_API_KEY`
- `OPENAI_MODEL`

Optional:
- `OPENAI_BASE_URL` (defaults to `https://api.openai.com/v1`)

The adapter currently supports plain text completion and JSON-object response mode. It does not advertise JSON Schema, tool calling, streaming, vision, or audio.

## Anthropic

Required:
- `ANTHROPIC_API_KEY`
- `ANTHROPIC_MODEL`

Optional:
- `ANTHROPIC_BASE_URL` (defaults to `https://api.anthropic.com`)
- `ANTHROPIC_API_VERSION` (defaults to `2023-06-01`)

The adapter currently supports plain text completion only. It does not advertise guaranteed structured output, tool calling, streaming, vision, or audio. A request requiring one of those capabilities is rejected before inference.

## SolenOS request controls

- `SOLENOS_COMPANION_TIMEOUT_SECONDS`: per-provider call timeout, bounded by the Companion request budget.
- `SOLENOS_COMPANION_REQUEST_BUDGET_SECONDS`: whole-turn budget, bounded to 10–22 seconds to preserve the existing HTTP response reserve.
- `SOLENOS_CONVERSATION_PROVIDER`: selected provider ID.

Do not store provider credentials in source control, client-side settings, conversation messages, or audit metadata. Configure credentials only as server-side environment secrets.

## Validation boundary

The adapter tests use mocked HTTP transports and do not validate live credentials, model availability, model quality, billing, rate limits, or production latency. Before switching production traffic, run the provider substitution regression suite against a non-production environment with explicit credentials and compare the same caregiver scenarios. Do not deploy or change Railway configuration as part of this document.

## Live provider acceptance

Run the same real Companion interaction corpus against the provider selected by
`SOLENOS_CONVERSATION_PROVIDER` in an isolated, non-production environment:

```powershell
$env:SOLENOS_CONVERSATION_PROVIDER = "openai" # or "anthropic" or "qwen"
$env:SOLENOS_RUN_LIVE_COMPANION_PROVIDER_EVAL = "1"
python -m pytest backend/live_tests/test_companion_provider_acceptance.py -q -s
```

The test requires a migrated PostgreSQL database and the selected provider's real
server-side credentials/model configuration. It calls the authenticated Companion
HTTP endpoint and asserts against the response actually returned by that provider.
It does not stub inference, fabricate sample replies, write care facts, or silently
switch to another provider. Run it separately for each provider to compare the same
cases. A passing run establishes only the tested provider/model/configuration and
the tested scenarios; it is not evidence that every provider, prompt, or deployment
configuration behaves identically.

For a sequential live comparison across all three adapters on Windows PowerShell, set
the PostgreSQL URL and all three providers' server-side credentials/model settings, then run:

```powershell
$env:DATABASE_URL = "postgresql://..."
.\backend\scripts\run_live_companion_provider_matrix.ps1
```

The runner fails on the first provider that is unconfigured or fails acceptance. It
does not skip a provider, substitute another provider, deploy, or modify Railway.
Use a disposable non-production PostgreSQL database because the live suite creates
test caregiver/person records.
