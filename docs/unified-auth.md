# Unified MLAI login and OAuth authorization server

The unified provider uses [Django OAuth Toolkit 3.4.1](https://django-oauth-toolkit.readthedocs.io/en/3.4.1/)
for client registrations, authorization codes, PKCE, access/refresh tokens and
revocation. Django supplies the login form and browser session. Applications register as
clients and enforce their own permissions. The provider authenticates active
users, including non-staff accounts; authentication does not grant administrator
access to any client application.

Chat is not migrated. See the [Chat authentication investigation](chat-authentication-investigation.md).

## Package ownership

```text
unified_auth/
├── apps.py              # Django app registration and lifecycle
├── constants.py         # Public URL prefix
├── redirects.py         # Callback transport policy
├── validators.py        # Project policy on top of the toolkit
├── views.py             # Login, logout, consent and identity views
├── urls.py              # Unified Auth routes
├── signals.py           # Account-change token revocation
├── throttles.py         # Login rate policy
├── templates/unified_auth/login.html
├── management/commands/register_unified_auth_client.py
└── tests/test_provider.py
```

The project composition root registers these routes directly. `core` continues
owning the user model and existing authentication flows. The app registers its
own lifecycle hooks and discovers its own templates and management command.
Toolkit models continue to own the provider schema; this packaging change adds
no models or migrations. The pre-existing `/api/v1/auth/logout/` endpoint stays
with `core`; Unified Auth's screen uses `/api/v1/auth/session/logout/`.

## Endpoints

Unified Auth is installed with the backend. Its endpoints share the
`/api/v1/auth/` prefix with the existing core routes.

| Endpoint | Owner / behavior |
| --- | --- |
| `login/`, `session/logout/` | Django login/session; unified login supports ordinary active users |
| `authorize/` | Toolkit authorization-code flow and explicit application consent |
| `token/` | Toolkit code exchange and refresh rotation |
| `revoke_token/` | Toolkit token revocation |
| `userinfo/` | Toolkit bearer validation, then live MLAI identity claims |

The authorization callback includes an `iss` parameter. Clients must compare it
with their configured issuer (`MLAI_UNIFIED_AUTH_ISSUER`, default
`https://api.mlai.au` in production) before exchanging the code. This OAuth
issuer parameter is separate from an OpenID Connect ID token.

The only initial scope is `profile`. Userinfo returns `id`, `name`,
`is_superuser`, `client_id`, `audience` (the registered client ID), and `scope`.
Consumers must verify their expected client/audience and enforce their own
permissions. Signing in does not imply admin status. Chat access, membership,
relay identity and existing JWT APIs are not granted by these tokens.

PKCE is required and only S256 may issue a code. Codes live for 60 seconds,
access tokens for 15 minutes. New access and refresh tokens are stored as
SHA-256 lookup checksums; their usable values are not retained in database rows.
Existing plaintext token rows, if any, remain readable until they expire or are revoked.
Refresh tokens use rotation and reuse protection,
and expire after one day of inactivity measured from the paired access token's
expiry. Each successful refresh starts a new window, so an active session can
continue beyond one day. Wildcard callbacks, public HTTP callbacks, password grants,
client-credentials grants, implicit grants and dynamic client registration are
not exposed. HTTPS callbacks require an exact registered URI. HTTP callbacks
use a registered loopback host and path. For registered 127.0.0.1 or [::1]
callbacks, the toolkit accepts any port chosen at authorization time. Localhost
requires the registered port because ALLOW_LOCALHOST_LOOPBACK is disabled.
The toolkit's client-management UI is not mounted publicly; operators register
clients using the command below or Django admin.

This release uses OAuth 2.0 plus a protected profile endpoint. It does not enable
OpenID Connect, ID tokens or discovery: the toolkit supports OIDC, but it needs
separate issuer/key configuration. This must not be advertised as an OIDC provider.
Existing MCP authorization discovery routes are untouched.

Account deactivation and current privileges are checked for every profile request.
Password or session-version changes revoke this provider's grants and tokens.
Before saving an authorization code or issuing tokens, the provider locks the
user row and rechecks the authenticated account in the same transaction.
The lock is held only during issuance, never while the consent page is open.
These hooks leave Chat token and session models alone. Unified Django logout ends the shared browser
session; individual applications also own their local sessions and token logout.
Each client chooses its session lifetime and refresh strategy within the
provider limits. Client-specific behavior belongs in that application’s documentation.

## Setup and rollout

1. Install the pinned requirements lock. Inspect the toolkit migration plan with
   `python manage.py migrate oauth2_provider --plan`.
   Apply only the specifically approved plan. The schema inventory is
   [unified-auth-schema.json](unified-auth-schema.json).
2. Verify the provider schema is present before starting the updated web and
   worker processes. Account changes can revoke credentials even before the
   first client is registered.
3. Explicitly register the first client:

   ```bash
   python manage.py register_unified_auth_client \
     --client-id example-portal --name "Example Portal" \
     --redirect-uri http://127.0.0.1:9000/auth/callback
   ```

   Use the provisioned HTTPS callback in production. Multiple callbacks can
   be supplied with repeated `--redirect-uri`. The port may vary for registered
   loopback IP callbacks as described above. This command writes registration
   records only; it applies no migrations and prints no credentials. Public
   clients use PKCE rather than a shared client secret. Consent remains required.
4. Configure the client application with the provider URL, registered client ID
   and registered callback. Consumers must verify their expected client/audience and
   apply their own authorization policy. Application-specific integration
   instructions belong in the client repository.

Keep tokens, passwords and authorization callback query strings out of logs.
The app-local login throttle inherits the existing auth-endpoint rate limit; ingress
should bound authorization/token traffic. Use HTTPS for all non-loopback traffic.
Do not register untrusted third-party clients as part of this first-party rollout.

## Tests

`python scripts/test_unified_auth.py` runs the real toolkit models and flow in a
disposable SQLite database. It applies only that test project's Django/provider
migration dependencies, then deletes the test database. It does not contact
external services or use production credentials. Tests cover a real non-staff
Django login, multi-client session reuse, consent, PKCE, replay, expiry,
wrong-client exchanges, privilege changes, password revocation, refresh and logout.

No migrations are generated by this integration; the provider's bundled schema
is supplied by the pinned toolkit package. A new provider version requires a
separately inspected and approved schema plan.
