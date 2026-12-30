# Private community onboarding

Source contract, 21 September 2026. Requires approval, creation and application
of `community_chat.0012_member_onboarding`; see
[the migration proposal](community-chat-onboarding-migration.md). This document
does not establish production readiness or a completed deployment.

## Account proof and admission

Set `COMMUNITY_CHAT_SIGNUP_ENABLED=true` only after the additive migration,
client rollout, disposable-database checks and email-provider validation.
The default is false. Supported clients send `onboarding_version: 1` in the
existing email-code request. For an unknown eligible email, an encrypted
short-lived recipient is stored on the challenge and a transactional code is
queued. No user is created before verification. The ciphertext is cleared on
consumption, resend invalidation, terminal failure or expiry cleanup.

A valid proof creates or reuses the case-insensitive canonical account, with
no usable password for new accounts. It issues an installation-scoped Chat
session. An applicant receives `status: onboarding_required`, an empty
`bootstrap_token`, and private `onboarding` state. A pending, rejected or
suspended application cannot bootstrap/enrol, authorize a desktop installation,
update a public profile or call protected community APIs. Own-account reads,
onboarding, privacy/deletion requests and sign-out remain available.

Previously verified Chat users retain membership without invented consent.
An active shared MLAI account alone does not prove community admission while
signup is enabled. Existing application decisions remain enforced when the
signup flag is disabled. The flag is not a suspension/revocation mechanism.

## Turnstile for sign-in and signup emails

`COMMUNITY_CHAT_TURNSTILE_ENABLED` defaults to false. In strict mode, every
`POST /api/v1/community-chat/auth/email-code/request/` needs a fresh
`turnstile_token`, including signup and resends on all platforms. Code
verification, session refreshes, shared website magic links and worker
retries of already queued mail are unchanged. This check reduces automated
requests. It does not establish identity or replace mailbox verification.

| Response | Client action |
| --- | --- |
| 403 `{"error":"turnstile_required"}` | Open the widget for this request. |
| 403 `{"error":"turnstile_invalid"}` | Discard the proof and let the user retry with a fresh widget. |
| 503 `{"error":"turnstile_unavailable"}` | Show a temporary failure and offer retry later. |
| 429 | Respect the existing cooldown. Get a new proof for the next attempt. |
| 202 | Continue to code entry with the existing generic response. |

The public, uncached widget lives at
`GET /api/v1/community-chat/auth/email-code/turnstile/`. It returns 404 when
disabled, unconfigured or served on an unlisted host. Never put email
addresses or tokens in widget URLs. Submit the result in the POST body only.
The server sends the token, a server-only secret and the trusted client IP
when known to [Cloudflare Siteverify](https://developers.cloudflare.com/turnstile/get-started/server-side-validation/).
It requires success, the exact action `chat_email_code` and an allowed
hostname. Because redemption can take time to propagate, the API also
atomically claims a SHA-256 digest of each accepted token for five minutes
in the shared cache. Rejected requests leave the send quota and any previous
code intact. A successful check consumes the proof even when the existing
send limits then apply.

### Local checks

Run `python scripts/test_without_database.py community_chat.tests.test_turnstile community_chat.tests.test_turnstile_widget` to check the API contract offline.
For the interactive demo, run `python scripts/preview_chat_turnstile.py` from
the backend checkout alongside the Chat preview on `http://127.0.0.1:4765`.
The backend binds to `127.0.0.1:4766` and accepts only the published dummy
token. The browser fetches the test widget from Cloudflare. The demo replaces
Siteverify and code delivery with synthetic responses, uses a fixed
`member@example.invalid` recipient, clears its own in-memory state between
attempts and blocks database access and outbound connections from the server.
The API marks successful demo responses with `"simulated": true`.

### Rollout

1. Configure a dedicated Managed widget for the API host serving the page.
   Set `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET` and `TURNSTILE_HOSTNAMES` in the
   API web service environment. Only the public site key goes to clients.
   Use comma-separated exact hostnames such as `api.mlai.au`, without schemes,
   ports or wildcards. Local loopback requires local debug mode and an explicit
   entry. Email workers need no Turnstile credentials.
2. Test
   signup, sign-in, resend, expired proofs, immediate replay and an unavailable
   verifier in staging first. [Cloudflare test keys](https://developers.cloudflare.com/turnstile/troubleshooting/testing/)
   omit the action on success, so use a real staging widget to check the full
   contract. Never weaken validation for test keys.
3. In the backend Actions settings, set the variable
   `COMMUNITY_CHAT_TURNSTILE_SITE_KEY` and secret `COMMUNITY_CHAT_TURNSTILE_SECRET`.
   Set the variable `COMMUNITY_CHAT_TURNSTILE_MODE` to `native-signin` during
   rollout, then deploy through the normal main release. Deployment checks
   changed credentials with Siteverify before replacing the web-only file
   `/etc/mlai/chat-turnstile/runtime.env`. An unset mode leaves the file alone.
4. Web requests always need a proof during rollout. Updated native apps send
   `turnstile_supported: true` on the first request and every resend. They
   receive the same challenge as web. While
   `COMMUNITY_CHAT_TURNSTILE_LEGACY_NATIVE_SIGNIN=true`, a native request from
   a matching app origin without either Turnstile field uses the existing
   sign-in-only flow. The server forces onboarding version zero, retains
   throttles and returns the same generic response regardless of membership.
   New users on old apps must first sign up at https://chat.mlai.au/home.
   Client claims can be imitated, so existing account email sends remain
   exposed to rate-limited requests until this exception is retired.
5. After compatible native versions are in use, set the mode to `strict` and
   deploy. For emergency rollback use `off` and deploy. This removes the
   web-only key pair and disables the check without a Cloudflare dependency.
   No schema change or email replay is needed.

## Public homepage sign-in button

The marketing homepage sends a credentialed GET to
`/api/v1/community-chat/auth/session/entry/`. The API accepts the configured
marketing origin and validates the browser's existing Chat refresh cookie.
A restorable session returns `{"signedIn": true, "initial": "C"}`. The initial
may be empty. A signed-out browser receives `{"signedIn": false}`.
The response is private and uncached. This read preserves session expiry and
credentials. Chat checks admission when the visitor opens `/home`.

## GET/PUT /api/v1/community-chat/account/onboarding/

Authentication is the existing Chat account session; bootstrap credentials
cannot submit answers. Exact-origin validation applies to cookie mutations.
The server derives the owner from the session and revalidates the user and
session under the existing user-first lock order before every write.

GET returns `{onboarding, profile}` with `Cache-Control: no-store`.
`onboarding` contains `available`, `required`, `status`, `basics_complete`,
the current `policy_version`, canonical policy URLs, own email/name, optional
preferences and the allowed city/interest choices. It contains no review notes
or other applicants' details. Account GET includes the same private state.

### My Startup while an application is under review

Password login, email-code verification, account restore and onboarding
reads and saves share the same private `onboarding` projection. The optional
boolean `can_access_my_startup` reports the current account decision. A
pending applicant needs `MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED` to enter.
The switch runs independently of one-step signup. Existing approved and
previously verified members keep their usual access. Correction requests
return to `incomplete`. Inactive, incomplete, rejected, suspended and
deletion-pending accounts cannot use the pending exception.

With `required: true`, Chat enrolment, company billing and points purchases
remain blocked. Each [startup operation](my-startup-api.md#joining-an-existing-team)
checks current account, team policy and role again. Roll out the server
projection before clients enable pending entry. On older servers, approved
members follow the ordinary path. For a missing or inconsistent pending
result, refresh once and then show review status with a retry.

These synthetic excerpts show the fields used for navigation.

| Response | JSON excerpt |
| --- | --- |
| Email code verified for an incomplete application | `{"status":"onboarding_required","bootstrap_token":"","onboarding":{"status":"incomplete","required":true,"can_access_my_startup":false}}` |
| GET account after approval | `{"onboarding":{"status":"approved","required":false,"can_access_my_startup":true}}` |
| GET onboarding during review, pending access disabled | `{"onboarding":{"status":"pending_review","required":true,"join_flow":"one_step","can_access_my_startup":false}}` |
| GET onboarding from an older server | `{"onboarding":{"status":"pending_review","required":true,"join_flow":"one_step"}}` |
| PUT join during review, pending access enabled | `{"onboarding":{"status":"pending_review","required":true,"join_flow":"one_step","can_access_my_startup":true},"next":"my_startup"}` |

### One-step application

When `COMMUNITY_CHAT_ONE_STEP_JOIN_ENABLED` is on, `join_flow` is
`one_step` and `intent_options` lists `startup`, `learn` and `explore`.
A single PUT can submit a first name, optional surname, the combined
agreement and the current policy version. Each name component allows
up to 80 characters. An optional workshop `invite` supplies cohort
information only. The client must submit the person's chosen intent.

```json
{"step":"join","first_name":"Alex","adult_and_terms":true,"policy_version":"2026-09-21","intent":"startup"}
```

Only a successful `join` PUT returns top-level `next`. It is `my_startup`
for startup intent and `home` otherwise. This preference can accompany a
pending decision. After an uncertain save, read the private state before
retrying. The existing `joined` event with source `membership.submitted`
records submission. Committee approval and team admission are separate
decisions. No startup is created or joined by this step.

### Two-step application

The existing `basics` and `complete` steps remain available. With one-step
signup off, the server returns `join_flow: "two_step"`, omits
`intent_options` and refuses one-step fields.

```json
{"step":"basics","first_name":"Alex","last_name":"Member","adult_confirmed":true,"accept_rules":true,"policy_version":"2026-09-21"}
```

New two-step applications require a first name and surname of up to 80
characters each. When one-step join is enabled, an existing member who
accepted an earlier policy with a single name can renew consent with that
same name and a blank surname. Incomplete applications saved without either
name resume the basics step and cannot complete or receive committee approval
until both are present. Already approved members keep access and can update
optional preferences without repeating onboarding. This validation change
requires no database migration.
Eligibility and agreement must be JSON `true`, and the version must match the
current policy. Three separate consent-purpose records track adulthood, terms
and the conduct rules in the canonical terms. No DOB is collected. Repeating
the same decision/version is idempotent.

```json
{"step":"complete","city":"Melbourne","interests":["research"]}
```

City and interests are optional; zero to three unique supported interest IDs
are allowed. Marketing is independent and uses an explicit boolean. Omission
does not grant permission. Sending `{"step":"complete","skip_personalisation":true}`
preserves previously saved preferences and ignores all optional edits. Unknown
fields, including owner IDs and admission status, are rejected.

New members must complete basics before submission. Exact reserved official
names, obvious links and active committee-defined exact/whole-word rules send
applications to review. Familiarity, short names, ethnicity and punctuation
are not rejection rules. Ordinary submissions approve automatically. Only
approved names are copied into the canonical public profile. Existing members
edit optional preferences without repeating signup, and public-name changes
continue through the versioned profile API with impersonation checks.

## Committee review and consent

Django admin provides a permissioned queue with status/city filters and name or
email search. Staff with change permission can approve eligible pending
applications, request correction or reject them. Actions recheck eligibility
under user/profile locks and record the reviewer/time plus an admin audit log.
Consent evidence is read-only in admin. Members can correct a pending name and
resubmit. No review deadline, automatic status email or marketing campaign is
promised or triggered.

The `suspended` state is enforced by the account gate, but this release does
not add an admin suspension workflow. Existing device/relay revocation must
still be used when removing a previously admitted member; changing a profile
status alone does not remove an already-issued relay membership.

The [community CRM reconciler](member-platform-authority.md#independent-opt-in-reconciliation)
creates or links a contact once a verified, active account submits onboarding,
including applications awaiting review. An unfinished application does not create
a contact. Marketing history independently distinguishes not asked, no and yes.
An affirmative choice from an approved member can grant marketing permission,
and profile edits record withdrawals. Post-commit refreshes and periodic recovery
create no marketing campaign or remote subscription. Sends must use current
purpose-specific permission and existing suppression/unsubscribe state. AI-sharing consent is
unchanged and separate. Private onboarding answers are never public metadata.

## Rollback and validation

Disable signup to pause new applicants and preference writes. Preserve the
tables and audit history; do not backfill acceptance or erase applications.
Existing session/device authorization and rejected/pending decisions remain
enforced. Keep deployment disabled until the exact migration and disposable
test migration closure are approved.

Run `community_chat.tests.test_onboarding` with the existing email-code,
desktop-auth, account-session, account-profile, privacy, bootstrap and Slack
regressions. PostgreSQL concurrency checks must cover simultaneous email
verification and application submission. Exercise new signup, skip, resume,
review/correction, old-client sign-in and cross-device approval against the
deployed backend before enabling general signup.

## Optional first-signup human check

Enable `COMMUNITY_CHAT_SIGNUP_FACE_CHECK_ENABLED=true` on the production web
service only after the updated email worker and page are running and
`chat_sign_in_code` routes to Resend. The ordinary request, Turnstile,
throttling, resend, device binding and verification contracts stay unchanged.
Unknown eligible version-1 recipients get a single-use link in the
`chat_signup_face` email. Returning members still receive their six digits
directly. Earlier issued challenges keep their original flow.

The link opens `/api/v1/community-chat/auth/email-code/face/` in a browser
on any camera-equipped device. Its signed fragment is removed from the
address bar. The page starts the camera only on request. The pinned
MediaPipe model and WASM run locally, with remote connections restricted
to the API origin. No face images, embeddings or landmark coordinates
are sent. The signed link, prompt proofs and discrete movements with
relative times go to the sibling `step/` endpoint. Treat the email link,
POST data and code as secrets. Keep click tracking off for auth emails.

The server asks for a random turn, then one or two blinks. It checks the
sequence and timing and atomically swaps the pending digest for a single
OTP digest. Only normal code consumption on the initiating installation
can create an account. The original expiry and failed-attempt limits apply.
Keep the initiating app or tab open. If a mail viewer blocks camera access,
open the original email link in Safari or Chrome or use a second device.
Camera permission waits over three seconds trigger a new turn prompt before
the on-screen instructions start. Playback must begin within 15 seconds or
the page stops the stream. The original email expiry still applies.
A lost final response requires a new email. This is basic friction against
static images. Scripted clients can fabricate gesture events. This feature
cannot establish identity or a unique person.

Use `?preview=1` without a fragment for a camera-only check that cannot issue
a code. To test a fresh signup, open the email on a phone or computer,
finish the prompts and enter the code back in the original app. Check
resend, camera denial and a second sign-in. For rollback, turn off the
issuance flag and roll the web service. Keep the updated page and worker
serving outstanding links through the email TTL. There is no schema change.

Local assets can be prepared with
`python scripts/fetch_chat_face_assets.py community_chat/static/chat-face/v1/vendor`.
The production build downloads and verifies the same pinned assets before
static collection. The camera UI and gesture tracker are adapted from
MLAI Chat's tools/human-check. MediaPipe license and notices ship under
`/static/chat-face/v1/vendor/`.
