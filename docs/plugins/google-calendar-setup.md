# Google Calendar plugin setup

Google Calendar is the first SolenOS plugin. The initial integration is read-only: it lists calendars, reads events from calendars the caregiver explicitly approves, and records access decisions in the CUAF audit ledger. Calendar events remain external, unreviewed information and are not written into the Living Care Record.

## Paused by default

Google Calendar is disabled by default in SolenOS. The backend setting `GOOGLE_CALENDAR_ENABLED` defaults to `false`; do not add Google OAuth credentials or enable this flag while the integration is paused. The plugin registry reports `available: false` and `status: unavailable`, the caregiver UI does not offer authorization, and OAuth, synchronization, calendar-intelligence and new CUAF calendar-grant endpoints return HTTP 503. Existing caregiver grants can still be revoked through the CUAF permission controls. The registry also remains unavailable if the operator flag is enabled but any OAuth secret is missing or the Fernet key is invalid; credentials must be complete before caregivers see a connect action. Existing encrypted connection and event records are retained; disabling the feature does not delete caregiver data. Core SolenOS startup and care workflows do not depend on Google credentials.

To deliberately resume a future rollout, first complete the release gate below, then set `GOOGLE_CALENDAR_ENABLED=true` alongside all four required secrets in Railway. Do not enable it merely to remove the paused message.

## Required Google Cloud configuration

1. Create or select a Google Cloud project.
2. Enable the Google Calendar API.
3. Configure the OAuth consent screen for the intended audience. While the application is in testing mode, add each tester as an allowed test user.
4. Create an OAuth client ID of type **Web application**.
5. Add this exact authorized redirect URI:

   `https://solenosai.netlify.app/workspace/plugins`

   For a different production frontend hostname, use that exact workspace route instead. The URI configured in Google Cloud and Railway must match exactly.
6. Keep the OAuth client secret on the backend only. Never add it to Next.js public environment variables.

The requested provider scope is `https://www.googleapis.com/auth/calendar.readonly`.

## Railway backend variables

Set these variables on the SolenOS backend service:

- `GOOGLE_OAUTH_CLIENT_ID`: the Google OAuth web-client ID.
- `GOOGLE_OAUTH_CLIENT_SECRET`: the corresponding client secret.
- `GOOGLE_OAUTH_REDIRECT_URI`: the exact frontend redirect URI above.
- `PLUGIN_TOKEN_ENCRYPTION_KEY`: a Fernet key used to encrypt OAuth access and refresh tokens before PostgreSQL persistence.

Generate a Fernet key in a trusted local Python environment:

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Store the output as the Railway secret `PLUGIN_TOKEN_ENCRYPTION_KEY`. Do not commit it, send it to the frontend, or paste it into source control. Back it up in the organization's secret manager.

For planned key rotation, set the new key as `PLUGIN_TOKEN_ENCRYPTION_KEY` and place the previous key in `PLUGIN_TOKEN_ENCRYPTION_PREVIOUS_KEYS` (comma-separated if more than one). Deploy the new keyring, then use the authenticated `POST /api/v1/calendar-intelligence/encryption/rotate` endpoint for each caregiver integration. Start with `{"batch_size":200}`; while the response says `more: true`, repeat with the returned `after_event_id`. The first batch also re-wraps that caregiver's OAuth tokens and sync checkpoints. Event payloads, normalized details, caregiver notes and event-version snapshots are re-encrypted without exposing plaintext to the caller. Do not remove old keys until every caregiver's retained calendar data and connection rows have completed rotation. This endpoint is caregiver-scoped; a global operator rotation orchestrator is not yet implemented. Never remove the old key immediately after changing the active key. Losing all keys that can decrypt retained data requires deleting that data or reconnecting the affected integration.

## Runtime behavior and safety boundaries

- OAuth start and callback require the same authenticated caregiver session.
- OAuth state is random, hashed at rest, single-use, short-lived and PostgreSQL row-level scoped.
- Provider access and refresh tokens are encrypted at rest using the configured Fernet key.
- Calendar event reads require a separate CUAF permission for the selected calendar. That grant expires after 90 days and can be revoked independently.
- Synchronization is caregiver-triggered from Connected Apps. The current release uses paginated full/incremental sync with encrypted sync tokens, retry/backoff and invalid-token recovery. It does not yet register Google push webhooks or run a scheduled background sync; the UI must not imply that the calendar is continuously current.
- Disconnecting clears locally stored credentials, sync checkpoints and locally retained calendar event/version content, and revokes all calendar grants. Revoking one calendar also deletes that calendar's retained event data. Expired 90-day grants are marked expired and their local calendar content is purged when the caregiver next opens Connected Apps. Google's token-revocation endpoint is called best-effort; local revocation is authoritative.
- Event payloads and normalized event details are encrypted before PostgreSQL persistence. Only bounded classification metadata and scheduling fields remain queryable for indexing.
- Calendar event data is external and unverified. Caregiver confirmation records understanding but does not create an LCR assertion. Linking a confirmed event to an existing SolenOS appointment is a separate caregiver-initiated action. No plugin endpoint automatically writes LCR assertions.
- Event classification is a conservative, deterministic keyword proposal, not an AI medical interpretation. It records matched fields and asks for caregiver clarification when evidence is weak or categories conflict. It does not use LCR context to infer what an event means.
- Caregiver clarification notes are encrypted at rest, included in the CUAF action fingerprint, and returned only through the same caregiver-scoped calendar views. They remain caregiver notes, not LCR assertions.
- Provider event changes are versioned. Changes to title, description or location invalidate the prior understanding and require reconfirmation; schedule-only changes retain the caregiver's classification. Sparse cancellation tombstones preserve the last known title/time while recording the cancellation separately. A cancellation or removal never proves that a visit did or did not occur.
- Connected Apps surfaces definite timed overlaps among the displayed synchronized events. All-day or incomplete-time events are not treated as definite conflicts, and an overlap is only a scheduling warning, not a conclusion that two care activities cannot both happen.
- A caregiver can explicitly add a confirmed, future, timed event as a SolenOS appointment. The action copies only its title, scheduled time and location with external/unverified provenance; past and all-day events are not imported as if attendance or a time were known. The action does not create clinical history.
- Calendar source time zones are preserved and shown alongside the caregiver device's local time when they differ.
- The public marketplace and third-party plugin installation are not enabled.

## Release gate

Do not describe the integration as production-connected until the Google Cloud OAuth client and Railway secrets are configured and a real Google account successfully completes OAuth, calendar selection, event retrieval, permission revocation and disconnect testing.
