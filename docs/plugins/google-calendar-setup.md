# Google Calendar plugin setup

Google Calendar is the first SolenOS plugin. The initial integration is read-only: it lists calendars, reads events from calendars the caregiver explicitly approves, and records access decisions in the CUAF audit ledger. Calendar events remain external, unreviewed information and are not written into the Living Care Record.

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

Store the output as a Railway secret. Do not commit it, send it to the frontend, or paste it into source control. Back it up in the organization's secret manager. Losing or changing this key without re-encrypting existing rows makes saved provider tokens unreadable; affected caregivers will need to reconnect.

## Runtime behavior and safety boundaries

- OAuth start and callback require the same authenticated caregiver session.
- OAuth state is random, hashed at rest, single-use, short-lived and PostgreSQL row-level scoped.
- Provider access and refresh tokens are encrypted at rest using the configured Fernet key.
- Calendar event reads require a separate CUAF permission for the selected calendar. That grant expires after 90 days and can be revoked independently.
- Disconnecting clears locally stored credentials and revokes all calendar grants. Google's token-revocation endpoint is called best-effort; local revocation is authoritative.
- Calendar event data is returned as `external_unreviewed`. It is not an LCR assertion and no plugin endpoint in this release writes to the LCR.
- The public marketplace and third-party plugin installation are not enabled.

## Release gate

Do not describe the integration as production-connected until the Google Cloud OAuth client and Railway secrets are configured and a real Google account successfully completes OAuth, calendar selection, event retrieval, permission revocation and disconnect testing.
