# Company Context portal sign-in

Company Context reuses the existing Django `/admin/login/` screen. Credentials
are entered only on MLAI backend. The current policy permits active Django
superusers; staff-only accounts, Points Admin flags and Chat tokens do not grant
Company Context administration. This adds an authentication handoff, not a new
copy of organizational memory. It requires no database migration.

## Configure and deploy

Deploy backend support before the Company Context portal login release. The
feature is unavailable until an exact redirect is configured:

```dotenv
COMPANY_CONTEXT_CLIENT_ID=company-context
COMPANY_CONTEXT_REDIRECT_URI=https://context.example.org/auth/callback
```

Use the actual provisioned HTTPS portal hostname. Development permits an exact
HTTP loopback callback such as `http://127.0.0.1:8090/auth/callback`. Wildcards,
query strings, fragments, credentials and public HTTP callbacks are rejected.
Only one registered client/callback is accepted by an environment.

The backend must use the existing shared Redis/Valkey cache across all web
processes: one-time codes and atomic replay markers depend on that shared store.
Production login fails closed unless the configured cache is a shared Redis
backend. Local-memory caches are accepted only with `DEBUG=True` for development.
Maintain ingress authentication rate limits; the view-level direct-peer limit
is a shared-cache backstop. Do not log authorization query strings or token
request/response bodies at the proxy or application boundary.

## Flow and API contract

1. The portal redirects to
   `GET /api/v1/auth/company-context/authorize/` with `response_type=code`, exact
   `client_id`/`redirect_uri`, random `state`, and PKCE `code_challenge` with
   `code_challenge_method=S256`.
2. Backend validates the client before redirecting an unauthenticated user to
   Django's CSRF-protected login form. After login it checks active superuser
   authority and redirects only to the registered callback with an opaque,
   one-time `code` and the original `state`. Codes expire after 60 seconds.
3. Company Context exchanges that code server-to-server via form-encoded
   `POST .../token/`, including `grant_type=authorization_code`, the same client
   and callback, and the original `code_verifier`. An atomic shared-cache claim
   permits only one exchange. Failed PKCE verification does not consume the code.
4. The response is `{access_token, token_type: "Bearer", expires_in: 900}`.
   Only Company Context receives and holds this dedicated token. It is not a
   generic MLAI JWT, a Chat token or permission to use other backend services.
5. `GET .../userinfo/` with `Authorization: Bearer <access_token>` validates the
   token's signature, 15-minute lifetime, service audience, registered client,
   and the user's current active/superuser status and session auth hash. It
   returns `{id: "...", name: "...", is_admin: true}` or 401; cache/backend
   failures deny access. Password/session-version changes invalidate the token.

Company Context gives the browser an opaque HttpOnly cookie; it never sends the
backend token to JavaScript or browser storage. Cookie-authenticated mutations
require the exact portal Origin and a per-session CSRF token. Public published
knowledge remains readable anonymously. Portal sessions expire after 15 minutes,
are held in process memory, and disappear on a portal restart. Sign-in again
reuses the Django session where available. Portal sign-out removes that portal
session; it does not log the user out of other MLAI applications.

Run `python scripts/test_company_context_auth.py` for the isolated, database-free
security tests. The script does not create a test database, apply migrations,
start services or contact an external provider.
