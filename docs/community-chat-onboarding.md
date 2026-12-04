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

PUT accepts one of two steps:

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
