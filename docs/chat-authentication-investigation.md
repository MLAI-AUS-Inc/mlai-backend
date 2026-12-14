# Chat authentication investigation

Code inspected 14 December 2026. This describes repository behavior and configured
defaults, not a verification of production feature flags or sessions. No Chat
source, routes, cookies, models, grants or client registration were changed.

## Findings

Chat shares the MLAI user/account database with Django. It runs its own
account-session and device-enrollment flow under `/api/v1/community-chat/`;
it does not currently establish the Django browser session used by the new
unified provider. An existing Chat login will therefore not automatically sign
someone into the new unified-login flow. That remains a future migration decision.

| Client | Sign-in | Result |
| --- | --- | --- |
| Web | Email-code request/verify; existing-account password sign-in where enabled | HttpOnly Chat access/refresh cookies, account session and device bootstrap |
| Desktop | Browser approval of a device/installation-bound state + PKCE handoff; email-code support also exists | Native Chat account credentials and a temporary bootstrap credential |
| Mobile | In-app email-code/password paths and device onboarding | Native account session and device bootstrap |

The web entry points are `auth/email-code/request/`, `auth/email-code/verify/`
and `auth/password/`. Email proofs bind the client ID, exact origin, installation
ID, device public key and platform. Password sign-in uses the existing Django
user/password verification helper, then issues Chat-specific credentials rather
than a Django login cookie or the unified provider's tokens.

For `mlai-chat-web`, account access/refresh tokens are delivered as HttpOnly
`mlai_chat_access` / `mlai_chat_refresh` cookies. Production cookies use Secure,
SameSite=None and the configured `.mlai.au` domain; mutations still enforce
approved/current origin and relevant public-key binding. The web response omits
raw access/refresh token values. Native client responses include their scoped
credentials, and the desktop stores those through its native platform commands.

Default account access lifetime is 900 seconds and the refresh session is 30
days. `auth/session/refresh/` rotates credentials and checks the origin/device
binding; logout revokes the relevant session. Backend sessions store token hashes
and retain user, client, installation, origin, public key, expiry and auth version.
Account inactivity, auth-version mismatch, revoked/expired sessions and conflicting
device ownership reject the credentials. Frontend Web Locks serialize browser
refresh across tabs and guard against stale refresh/account-switch responses.

Desktop `auth/device/start/`, `auth/device/authorize/` and
`auth/device/exchange/` implement a separate browser/native handoff. Approval
requires a valid Chat browser cookie session and the Chat browser origin. A
short-lived one-time code is bound to the original state, PKCE verifier, device
key, installation metadata and request/user identity. The exchange issues Chat
credentials; it does not issue generic MLAI authorization-server credentials.

MLAI account authentication and relay access are separate. Bootstrap/enrollment
proves control of the device/Nostr key and applies Chat membership checks before
binding it to the user. Replacing the login transport later must preserve that
binding, membership checks, revocation, origin checks and account-switch fences.

## Code evidence

Backend:

- [Account and device routes](../community_chat/urls.py)
- [Email-code, password, browser/native exchange and session views](../community_chat/views.py)
- [Account credential issuance, rotation and revocation](../community_chat/account_sessions.py)
- [Cookie settings](../community_chat/account_cookies.py)
- [Credential-specific authentication and origin checks](../community_chat/authentication.py)
- [Existing membership/bootstrap contract](mlai-chat-membership-bootstrap.md)

Frontend files inspected in the separate `mlai-chat` checkout:

- `desktop/src/features/onboarding/mlaiMembership.ts`: HTTP endpoints, client IDs,
  request credentials, email/password login and the desktop handoff.
- `desktop/src/features/onboarding/mlaiBrowserSession.ts`: browser refresh locking
  and stale-session handling.
- `desktop/src/features/onboarding/mlaiAccountSession.ts`: native account session
  storage/refresh through platform commands.
- `mobile/lib/features/onboarding/mobile_enrollment_provider.dart`: in-app
  email-code/password paths and account/device onboarding.

## Migration boundary

The unified provider starts with separately registered first-party clients. Chat is deliberately absent
from new-provider registrations and keeps all current endpoints and semantics.
Any future Chat migration needs its own plan, enrollment/device compatibility
tests, session transition and rollback strategy; reusing a new generic token must
not bypass Chat's existing membership or device checks. Passwordless Chat users
also need an explicit unified-login credential strategy before such a migration.
