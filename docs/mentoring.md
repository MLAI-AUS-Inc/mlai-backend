# Vibe Mentoring (pilot)

Status: opt-in pilot promoted from staging. `MENTOR_BOOKING_ENABLED` and
`MENTORING_GOOGLE_ENABLED` default to false. Source presence does not show whether
any environment has been deployed or enabled. Before merging or deploying the
backend, review [the main rollout and exact migration inventory](mentoring-main-rollout.md).

## What it is

Founders in MLAI Chat can book a paid session with a mentor. The founder sends
a short brief, the mentor accepts or declines, and Roo Points move through the
existing points ledger. New code lives in the top-level app `mentoring`; the
HTTP layer is `community_chat/mentoring_views.py`.

## Rules

- A mentor is a user with an active `MentorProfile`. Only an admin can set
  `is_active` through Mentoring admin or Django admin ("Vibe Mentoring"). Mentors cannot activate
  themselves. An admin can also change a mentor's price.
- Mentors select a session price of 10, 20, 30, 50, 80 or 130 Roo. A previously saved price remains valid until the mentor chooses a new one. Published quotes, settlement and session snapshots use the actual saved price.
- Mentors set their own weekly availability (windows per weekday in their own
  timezone), their own session length (30 to 60 minutes, multiples of 5; an existing mentor can keep a saved length), their
  price, bio, topics and location.
- Each mentor sets one location, "MLAI space" or "Video"; the founder does not
  choose. For video there is no mentor-supplied link: when the mentor accepts, MLAI
  creates a fresh Google Meet link for that session (see "Google Meet and free/busy"
  below). `meet_link` is shown only to the founder and the mentor, and only once the
  session is accepted (or completed).
- Mentors can set away dates: a list of inclusive local date ranges (`away_dates` on
  the profile, up to 20) with no bookings. Existing accepted sessions are not
  cancelled automatically; the mentor cancels them.
- Availability windows are wall-clock times in the mentor's timezone; slots advance
  in real time, so daylight saving gaps are skipped and a repeated hour is offered twice.
- New mentors default to 30 Roo Points for 30 minutes. Existing mentors keep their
  saved price and session length. The price is stored per mentor and snapshotted on
  each session.
- Each request carries a brief: stage, biggest struggle, outcome wanted, and an
  optional link.
- A request charges nothing. When the mentor accepts, an eligible Arcade
  pass covers the session or the founder pays the quoted Roo price.
- A request expires after 48 hours unanswered, or at the session start time if
  that is sooner. Scheduled discovery runs expiry and automatic completion.
  Session and availability reads also settle due bookings.
- The directory shows the completed-session count and a three-point average once three distinct founders have rated completed sessions. Individual feedback and comments remain private.

## Endpoints

All under `/api/v1/community-chat/`, using `CommunityChatAccountAuthentication`.
Responses are `Cache-Control: private, no-store`. Errors are
`{"code": "...", "detail": "..."}` (409 for business conflicts). Reads use
throttle scope `community_chat_mentoring`, writes `community_chat_mentoring_write`.
Everything returns 404 `mentor_booking_disabled` while the flag is off.

| Method and path | Purpose |
| --- | --- |
| GET `mentors/` | List active mentors (no email or Slack id) |
| GET `mentors/<id>/availability/?from=&to=` | Free slots (UTC ISO times), up to 31 days, default next 14, plus `busy_check` (`ok`, `failed` or `off`) |
| GET, PUT `mentor/profile/` | The mentor's own profile, weekly `availability` list and optional `busy_calendar_email` |
| POST `mentor/calendar-connections/google/authorize/` | Start Google consent. A signed-in mobile client may request `native_return: true` while retaining `/mentoring/settings` as the web fallback. When the response advertises `native_return: true`, the callback uses `mlaichat://connections?intent=mentoring_calendar` with status only. The app refreshes its own connections. |
| POST `mentor/sessions/` | Founder request: `mentor_id` (whole number), `starts_at`, `brief`, `client_request_id`, and `expected_price` (required, the whole-number price the founder was shown) |
| GET `mentor/sessions/?role=founder\|mentor&status=` | My sessions |
| POST `mentor/application/check/` | Invited user checks an invite `{token}`: `state` ready, submitted, approved, declined or paused. 404 `invite_invalid`, 403 `invite_wrong_user` (the detail names the invited address, masked, for an address-only invite), 410 `invite_expired` or `invite_revoked` |
| POST `mentor/application/` | Invited user submits the profile form with `token`; creates or updates their profile with `is_active` false. 409 `invite_used`, 409 `already_a_mentor` |
| POST `mentor/sessions/<uuid>/accept/` | Mentor accepts; the founder is charged now (409 `founder_insufficient_points` and the request stays open if they cannot pay) |
| POST `mentor/sessions/<uuid>/meeting/retry/` | Mentor asks for the Meet link again when `meeting_status` is `failed` or `unavailable` (409 `meeting_pending` while one is being made) |
| POST `mentor/sessions/<uuid>/decline/` | Mentor declines (no points move) |
| POST `mentor/sessions/<uuid>/cancel/` | Founder or mentor, only before the start time (refund if charged); 409 `session_started` once it has started |
| POST `mentor/sessions/<uuid>/complete/` | Mentor marks done, only once the session has ended (payout) |

### Staff-only Mentoring admin

Under `mentor/admin/`, same flag, authentication and throttles. Allowed callers are a
Chat owner or admin on a verified device, or an active Django staff or superuser
account; anyone else gets 403 `mentoring_admin_required`. `mentor/admin/access/` is
open to every signed-in member and returns `{"is_admin": bool}` so the client knows
whether to show the tab, plus `features.invite_email` (true while
`MENTOR_INVITE_EMAIL_ENABLED` is on and system email is configured).

| Method and path | Purpose |
| --- | --- |
| GET `access/` | `{is_admin, features: {invite_email}}` for the caller |
| GET `members/?q=` | `{members, email_candidate}`: active members by name or email (2+ characters, 10 results), never Slack placeholder accounts (`@slack.placeholder.com`, which cannot sign in). Each member has `is_mentor` and `pending_invite`. `email_candidate` is the typed address when it is a valid email no account owns |
| GET, POST `invites/` | List (`?status=pending\|used\|expired\|revoked`) or create `{user_id}` or `{email}`, with optional `send_email` (true) and `note` (plain text, 600 max). Creating revokes the person's earlier unused invites. With `send_email` and the email switched on, the invite is emailed and the response has `email: {status: "sent", to}` and no `link`. Otherwise, or when the email fails (`email.status` `failed` or `suppressed`), the response carries `link` once; only its hash is stored. Rows add `invited_email`, `has_account`, `emailed_at`, `send_count` and `email_status` (`none`, `sent`, `delivered`, `delayed`, `bounced`, `complained`, `failed`, `suppressed`) |
| POST `invites/preview/` | `{user_id}` or `{email}` and `note`: `{subject, from, reply_to, to, html, text}` of the email as it would go out, with a dummy link. Creates nothing. 409 `invite_email_off` |
| POST `invites/<id>/resend/` | Waiting or expired invite: new token (the old link stops working), 14 more days, emailed again with optional `note`. 409 `invite_used`, `invite_revoked`, `invite_email_off` |
| POST `invites/<id>/revoke/` | Revoke an unused invite (records `revoked_by`); 409 `invite_used` if used |
| GET `applications/?state=pending\|rejected` | Inactive profiles that came from a used invite and were never approved or paused |
| GET `applications/<profile_id>/` | The full application |
| POST `applications/<profile_id>/approve/`, `.../reject/` | Approve sets `is_active` and `approved_at`; reject keeps it inactive and sets `rejected_at`. Both record `reviewed_by`. 409 `not_an_application` otherwise |
| GET `mentors/` | Active or paused mentors with price, length, location and sessions count |
| POST `mentors/<profile_id>/pause/`, `.../unpause/` | Toggle `is_active` (sets or clears `paused_at`); existing sessions are untouched |
| GET `sessions/?status=&problem=` | All sessions, newest first (200 max). `problem` is `meeting_failed`, `stale_pending` or `notification_failed`; each row has a `flags` list |

A missing or non-integer `expected_price` returns 400 `expected_price_required`; a
mismatch with the mentor's current price returns 400 `price_changed`. A boolean or
non-integer `mentor_id` returns 400 `invalid_mentor_id`. When the flag is off the
flag is checked before authentication and throttling, so every caller gets 404.
If an action hits a request that has just expired, the expiry is committed
first and the call then returns 409 `request_expired`.

Creating a request is idempotent per founder through `client_request_id`. A
repeat with the same id and same mentor and time returns the original session
with 200 (even if the mentor was deactivated or the price changed in between); a
different mentor or time returns 409 `idempotency_conflict`. A
Postgres advisory locks (per mentor, per founder and per request id) serialise
writers, like `MeetingRoomService`, so the two-founders-one-slot and
one-founder-two-mentors races are closed.

Important: overlap protection relies on those Postgres advisory locks plus a slot
recheck inside the transaction. Production and staging are Postgres. On any other
database (for example SQLite in a local run) the locks are no-ops, so double
bookings are not prevented there. There is no database constraint yet; see the open
items in the migration proposal.

The home endpoint exposes `feature_flags.mentor_booking`.

## Points flow

Both in-person and video sessions use the [community spending limit](roo-chat-only-points.md#mobile-roo-points-wallet).
Purchased website top-ups and earned points can pay for sessions. Apple
in-app credits only fund digital tools. Both instant bookings and mentor
acceptance check the eligible funds when charging the founder.

An [Arcade mentorship pass](mlai-arcade.md) covers one session with a positive
published price **below 100 Roo**. The signed-in founder sees `arcade_pass` on
eligible directory entries and instant quotes. A true value means the founder
owes no Roo. Keep sending the published `price_roo` as `expected_price`. This
preserves the mentor's payout and the price-change check. On a legacy request
shown as free, include `require_arcade_pass: true`. Instant quotes bind this
condition in their signature.

The first eligible booking to reach payment uses the pass automatically, at
instant booking or on mentor acceptance. A pending request does not reserve a
pass. If a pass promised on a quote or request has already been used, payment
fails with 409 `arcade_pass_unavailable` and no Roo is spent. The founder's
session and instant attempt include `arcade_pass` to identify the payment
terms. Cancellation before the session starts or failed instant setup
restores the same pass. No wallet debit or refund occurs on a pass booking.
The mentor still receives the full saved price on completion.

All movements use `PointsService`, ledger source `MANUAL`, reference type
`MENTOR_SESSION`. The following payment rules apply when paying with Roo.

1. Request: nothing is charged. The service only checks the founder's available
   balance and returns 409 `insufficient_points` early if it is below the price.
2. Accept: the price snapshot is spent from the founder, key
   `mentor_charge:{session id}`. If the founder's balance is now too low the accept
   fails with 409 `founder_insufficient_points` and the session stays `requested`.
3. Decline and expiry: no points move, because nothing was charged.
4. Cancel (founder or mentor), only before the session start time; from the start
   on it is refused with 409 `session_started`. If the founder was charged, refund with key
   `mentor_release:{session id}`, restoring the purchased and earned split. Cancelling
   a request that was never accepted moves no points.
5. Completion (mentor marks done after the session ends, or automatically 24 hours
   after the end): the price is awarded to the mentor as plain Roo points through
   `award()`, key `mentor_payout:{session id}`. The ledger row carries the fixed label
   `MENTORING` in `created_by_slack_id`, not the mentor's Slack id, so a payout never
   counts against a points-admin weekly allowance (rows paid earlier keep the old value).

The mentor can choose **Mark done** in **My sessions** at or after the booked
end. Feedback and approval of the mentor profile do not release a payment.
The automatic path becomes eligible after `MENTOR_AUTO_COMPLETE_HOURS` (default
24). For a linked calendar event it waits for a successful sync within the
last five minutes with no active claim. Sessions waiting on sync are skipped
before applying the batch limit. A manual completion that triggers automatic
settlement returns the same success as a replay.

For positive-price sessions only the mentor sees `payout_status`. Accepted
sessions return `pending` and `auto_complete_hours`. Completed sessions return
`credited` for a matching linked earn entry, otherwise `unverified`. No ledger
identifiers or balances are returned. The Chat home response uses the same
user's wallet. Current balance reflects spending and holds. Lifetime earned
includes the payout. Purchased points are unchanged.

### Investigating a missing payout

With separate authorization, inspect only the reported session and verified
mentor account in a read-only transaction. Do **not** use the sessions API as
a dry run because it settles due bookings.

1. Check status, booked end, saved price, charge or redeemed pass, cancellation,
   refund, calendar sync and the configured delay. Exclude zero-price, refunded,
   unconfirmed or cancelled sessions. Treat stale calendar checks as pending.
2. Match the payout link and unique `mentor_payout:{session id}` against the
   mentor user, EARN kind, MANUAL source, MENTOR_SESSION reference and exact
   saved amount. Check for any other EARN with the same reference and for
   account transfers. A missing link alone does not establish missing credit.
3. For eligible accepted rows the regular settlement path retries under locks
   using the original key. A failed transaction rolls back both the status and
   award. Recheck for one linked credit after processing. Never issue a manual
   duplicate. Escalate completed rows without a matching credit or with an
   ambiguous account for separate review before any repair.

Known side effect: `PointsService.award` raises the mentor's lifetime earned
total, which also gates the Conference Room and committee eligibility. Maintainers
decided this is fine: the payout is plain Roo points, with no special earned handling.

Deleting a user deletes their mentor profile and sessions (cascade) so account deletion
is never blocked; ledger rows are separate and stay. If a charged, not yet completed
session is removed that way, the other party is not refunded automatically, so handle
those sessions (cancel them first) as part of account deletion.

## Notifications

A new request sends the mentor a Slack DM through `SlackService.send_dm`, best
effort, after the booking transaction commits (via `transaction.on_commit`; on staging,
where requests are atomic, that is when the request commits). The DM runs in the
request thread, so a slow Slack call delays the response by up to its timeout. It is
not queued, only when the mentor has a Slack id. The outcome is stored in
`notification_status` (pending, sent, failed, skipped), never in `status`, so a
failed DM cannot change a booking. Mentors can also poll
`mentor/sessions/?role=mentor&status=requested`.

### Post-session feedback (three faces)

`mentoring/feedback.py`. The scheduler runner `mentor_session_feedback` finds
sessions that are `accepted` or `completed` whose booked `ends_at` passed
`MENTOR_FEEDBACK_DELAY_MINUTES` (5) ago, at most `MENTOR_FEEDBACK_MAX_AGE_HOURS`
(24) ago and not before `MENTOR_FEEDBACK_NOT_BEFORE`. It skips a session while a
calendar time change is pending. For each, it creates one `MentorSessionFeedback`
row for the founder (unique per session and person) and sends:

- an email (`system_email` key `mentor_session_feedback`, Resend, optional mail with
  `List-Unsubscribe`), idempotency key `mentor-feedback/{row}/email`;
- a Roo Slack DM with three URL buttons. The DM is claimed before posting, so a
  crash never posts twice. Its channel and ts are stored so it can be edited.

Each face links to `GET /api/v1/mentoring/feedback/{token}/?r=happy|neutral|sad|no_show`.
The token is an HMAC over the row id (no token stored), valid
`MENTOR_FEEDBACK_TOKEN_DAYS` (30). A GET never writes, because mail scanners open
every link. The page submits the rating itself with a nonce'd script; without
JavaScript it shows a Confirm button. `POST` records the answer (latest wins, history
kept). `POST .../comment/` saves an optional comment. `GET/POST .../unsubscribe/` stops
the emails (`MentorFeedbackOptOut`); Slack still asks. Three different faces within
seconds of the send set `suspect_scanner` and never alert.

An answer edits the Slack DM to say thanks. "Not great" or "Didn't happen" posts once
to `MENTOR_FEEDBACK_ALERT_CHANNEL`, and later changes and comments reply in that
thread. Founders can also rate in MLAI Chat:
`POST mentor/sessions/{id}/feedback/` with `{rating, comment?}` (`can_rate` and
`my_feedback` on the founder's session). Staff see `feedback` in Mentoring admin ›
Sessions; read-only staff see the face only, never the comment. Mentors never see it.
Delivery outcomes stay on the feedback row and never change the session.

## Google Meet and free/busy

Code: `mentoring/google.py`. One MLAI-owned free Google account (consumer Gmail, not
Workspace) is the organiser. Mentor and mentee Google accounts are never used to sign
in. Plain HTTPS through `requests`; no new dependency. Everything is off unless
`MENTORING_GOOGLE_ENABLED` is true and the three credentials are set, and it is always
unavailable on isolated staging (capability `google`, never called).

- Accept: after the charge commits (`transaction.on_commit`, best effort like the Slack
  DM) a fresh Meet link is made for every video session. Primary path: Meet REST API
  `POST https://meet.googleapis.com/v2/spaces` with `accessType: OPEN`, then a Calendar
  event on the MLAI account's primary calendar inviting the mentor and the founder
  (`sendUpdates=all`), the link in location and description. If the Meet call fails with a
  permission or feature error, fallback: a Calendar event with `conferenceData.createRequest`
  (`hangoutsMeet`, requestId = session id), reading `hangoutLink` and polling once if pending.
  The path used is stored in `meeting_path` (`meet_api` or `calendar`).
- Session fields: `meet_link`, `calendar_event_id`, `meeting_status` (`pending`, `created`,
  `failed`, `unavailable`), `meeting_error` (short code such as `permission`, `network`,
  `google_off`). A failure never undoes the acceptance. The mentor can retry with
  `POST mentor/sessions/<id>/meeting/retry/`. Each attempt stamps `meeting_claimed_at`; a
  `pending` claim younger than 2 minutes (`MEETING_CLAIM_TIMEOUT_SECONDS`) still answers 409
  `meeting_pending`, an older one (the process died after the commit) is reclaimed by the
  retry. A retry never charges again. The session JSON reports a stale `pending` as `failed` (no write on read) so clients offer Retry. The Calendar event id is fixed per session
  (`mlaimentor` + the session UUID hex) and stored before the insert, so a retry reuses an
  existing event instead of inserting a second, and a cancel can always delete it. With Google off or on staging the status is
  `unavailable`.
- Cancel after a meeting exists: the Calendar event is deleted (best effort; guests are told).
- Slots: both booking modes read the mentor's selected personal conflict calendars.
  A mentor without personal connection history can use an explicitly verified legacy
  shared calendar. Missing or unsuccessful verification returns no slots. New legacy
  requests and acceptance check fresh external conflicts outside database locks, then
  validate configuration revisions and check age under lock before writing/charging.
  Saved scheduling policies apply to new sessions; their buffers are frozen. Existing
  legacy sessions retain their stored zero buffers. See [automatic capture](mentoring-automatic-capture.md).
- Responses: `meet_link` and `meeting_status` appear only for video sessions that are
  accepted or completed, and sessions are only ever returned to their two participants.
  `busy_calendar_email` is returned only on the mentor's own profile.

## Google setup (for maintainers)

1. Create a free Google account just for MLAI mentoring (a normal Gmail address, not
   Workspace). Use a shared mailbox the team controls, and turn on two-step sign-in.
2. In Google Cloud Console (signed in as that account) create a project. Enable two APIs:
   "Google Calendar API" and "Google Meet REST API". Set up the OAuth consent screen
   (External; add the MLAI account as a test user, and publish the app to Production so the
   refresh token does not expire after seven days).
3. Create an OAuth client (type "Desktop app" or "Web application"). This gives a client
   id and a client secret.
4. Do a one-time sign-in as the MLAI account to grant these scopes:
   `https://www.googleapis.com/auth/calendar.events` (create and delete events),
   `https://www.googleapis.com/auth/calendar.freebusy` (busy times) and
   `https://www.googleapis.com/auth/meetings.space.created` (create Meet spaces).
   Use Google's OAuth consent flow (for example the OAuth 2.0 Playground with your own
   client id and secret, or a local one-off sign-in). Ask for offline access so Google returns a
   refresh token, and copy only the refresh token. This repo deliberately has no script that
   stores secrets.
5. Put the three values in the backend environment, never in git or docs:
   `MENTORING_GOOGLE_CLIENT_ID`, `MENTORING_GOOGLE_CLIENT_SECRET`,
   `MENTORING_GOOGLE_REFRESH_TOKEN`, then set `MENTORING_GOOGLE_ENABLED=true`. They go in the
   secrets store; until then keep them only in the host env file.
6. Mentor step, "Share free/busy with <MLAI account>": in Google Calendar on the web, open
   Settings, pick the calendar, "Share with specific people or groups", add the MLAI
   account's address with the permission "See only free/busy (hide details)". Then the mentor
   saves that calendar's email address as `busy_calendar_email` on their mentor profile. The
   mentor never signs in to MLAI's Google.

Open questions that need a live test before the pilot relies on them:

- Can a free consumer account call Meet `spaces.create` with `accessType: OPEN`? If not, the
  Calendar `conferenceData` fallback is used automatically; check `meeting_path` on a test
  session to see which path was taken.
- Can guests join the call when the organiser (the MLAI account) is not present? This decides
  whether sessions can start with only the mentor and founder.

## Rollout order

1. Review both existing mentoring migrations and the exact target plan against
   [the main rollout](mentoring-main-rollout.md); approval is environment-specific.
2. Run `mentoring.tests.test_booking_database` against an approved disposable
   PostgreSQL database.
3. Apply the migration before or with the code (the app's tables must exist before
   any user deletion or admin page touches them). The deployer sets
   `APPROVED_MIGRATION_PLAN_SHA256` on the host (see the proposal for the exact value
   and how to recompute it), then merge and deploy (the flag is off, so nothing
   changes for users).
4. In Django admin create a `MentorProfile` per mentor and tick active; mentors
   fill in availability and connect their personal Google conflict calendars. A mentor without personal connection history may instead configure a verifiable shared calendar; unverified calendars cannot accept new requests.
5. Set `MENTOR_BOOKING_ENABLED=true` in the host env and restart.
6. Release the chat clients that read `feature_flags.mentor_booking`.

## Settings

`MENTOR_BOOKING_ENABLED` (false), `MENTOR_REQUEST_TTL_HOURS` (48),
`MENTOR_AUTO_COMPLETE_HOURS` (24), `MENTORING_GOOGLE_ENABLED` (false),
`MENTORING_GOOGLE_CLIENT_ID`, `MENTORING_GOOGLE_CLIENT_SECRET`, `MENTORING_GOOGLE_REFRESH_TOKEN`
(all empty, env only), `COMMUNITY_CHAT_MENTORING_RATE` (60/minute),
`COMMUNITY_CHAT_MENTORING_WRITE_RATE` (20/minute).
Post-session feedback: `MENTOR_FEEDBACK_ENABLED` (false), `MENTOR_FEEDBACK_NOT_BEFORE`
(empty: the runner refuses to run), `MENTOR_FEEDBACK_CHANNELS` (`email,slack`),
`MENTOR_FEEDBACK_DELAY_MINUTES` (5), `MENTOR_FEEDBACK_MAX_AGE_HOURS` (24),
`MENTOR_FEEDBACK_MAX_PER_TICK` (20), `MENTOR_FEEDBACK_TOKEN_DAYS` (30),
`MENTOR_FEEDBACK_ALERT_CHANNEL` (empty: no staff alerts).

## Tests

No-database suites, registered in `.github/workflows/deploy.yml`:
`python scripts/test_without_database.py mentoring.tests.test_scheduling_unit mentoring.tests.test_google_unit mentoring.tests.test_service_unit mentoring.tests.test_dst_unit community_chat.tests.test_mentoring_views_unit`.
The PostgreSQL suite `mentoring.tests.test_booking_database` exercises real ledger
charges, refunds and payouts, replayed actions, low-balance requests, lazy
completion, competing founders and simultaneous retries. It runs in the existing
PostgreSQL CI lane. Migration execution requires approval for that environment.

## Becoming a mentor (invite only)

Nobody can apply without an invite. Staff issue an invite through Mentoring admin or add a Mentor invite in Django admin for an
existing user or for an email address with no account yet. With `MENTOR_INVITE_EMAIL_ENABLED`
on, Mentoring admin emails the invite (system_email, `mentor_invite`; replies go to the staff
member who sent it) after a confirm step with a preview; staff can still choose to copy a link
instead. An address-only invite is bound to the account that first opens it signed in with
that address (including an alias); signing up through MLAI Chat's email code proves the
address. The single-use link (`<chat url>/mentoring/apply?mentor_invite=<token>`) is
shown once and only its SHA-256 is stored. It expires after 14 days by default and can
be revoked from the list. The invited user, signed in as that user, fills the form
(headline, bio, topics, price 1 to 1000 Roo default 40, session length, location,
weekly availability, optional booking questions). Submitting creates or updates their
profile with `is_active` false and uses up the invite. MLAI staff approve through Mentoring admin or by ticking
`is_active` on the Mentor profile in Django admin. Until then the applicant sees "submitted,
MLAI will review" and no Mentor hub. An applicant cannot edit after submitting; staff
issue a new invite if they need to resubmit.

## Booking questions

Each mentor can set up to 8 questions (text up to 200 characters, required or
optional, answers up to 1000 characters) in Mentor settings (`brief_questions` on the
profile). An empty list means the default four (stage, struggle, outcome, optional
https link). The founder sends `brief.answers` as `[{id, answer}]` (the old
`{stage, struggle, outcome, link}` shape still works for the default questions). The
question text is copied onto the session with the answers (`brief_answers`), so later
edits never change past bookings; older sessions are shown from their four old fields.

## Mentor introduction videos

The signed-in active mentor can create a private portrait film and publish it to the signed-in mentoring directory. A published film stays visible while its replacement is recorded, framed and reviewed. URLs expire and are minted for an exact object generation. Access requires the existing mentoring flag. The production deploy always runs the introduction worker. Configure `MENTOR_INTRO_OWNER_IDS` and `MENTOR_INTRO_VIEWER_IDS` there as comma-separated account IDs for the pilot. Empty values include every eligible account. Use `none` to keep a cohort closed.

All routes are under `/api/v1/community-chat/` with trailing slashes. The directory envelope advertises `introductions_enabled` and includes a nullable per-mentor `introduction` summary with `version`, `duration_ms`, `poster_ref` and `preview_ref`. The owner profile separately advertises the owner capability.

| Action | Route and request |
| --- | --- |
| Owner status | GET `mentor/profile/introduction/` returns revision, limits and published/draft descriptors including state, source dimensions, error code and timed caption cues. |
| Begin | POST `mentor/profile/introduction/uploads/` with `client_request_id` (UUID), `content_type`, `size_bytes`, optional boolean `capture`. PUT the bytes to `upload_url` using exactly the returned `upload_headers`, with no Chat credentials. Identical retries recover the intent. The source must be at most 200 MiB; up to eight new intents per mentor per rolling hour. |
| Complete | POST `mentor/profile/introduction/uploads/{version}/complete/` with optional normalized `crop: {x, y, width, height}`. An omitted crop requests an uncropped private proxy. |
| Frame | PUT `mentor/profile/introduction/{version}/framing/` with `revision` and the confirmed `crop`. Poll owner status after the worker receives the draft. |
| Owner review | GET `mentor/profile/introduction/{version}/playback/` returns short-lived derivative URLs. A proxy-only draft returns `framing_url` and null final-film fields. |
| Approve preview | POST `mentor/profile/introduction/{version}/approve/` with `revision` and optional `position` (0–1, defaults to centre). The approved draft reports `approved: true` while queued or processing. The worker prepares a portrait film, poster, GIF and timed transcript, then atomically replaces the current publication. Repeating approval for the same version is safe. |
| Captions | PUT `mentor/profile/introduction/{version}/captions/` with `revision, cues, language, silent`; cues contain integer `start_ms, end_ms, text`. Edit a reviewed draft or the current published version. Store timed, ordered plain text, or send an empty cue list and an explicit `silent: true`. |
| Publish / retry | POST `mentor/profile/introduction/{version}/publish/` or `retry/` with `revision`. A stale revision returns 409. |
| Discard / unpublish | DELETE `mentor/profile/introduction/drafts/{version}/` or `published/{version}/` with `revision`. |
| Directory grants | POST `mentors/introduction/posters/` with `versions` (up to 32 UUIDs). The response maps visible version IDs to poster URLs in `posters`. GET `mentors/{id}/introduction/preview/` on intentional hover. GET `mentors/{id}/introduction/playback/` on profile playback. Supply `?version={expected UUID}` when refreshing a grant; a replaced version returns 409. |

### Private storage and worker setup

1. Review the [schema proposal](migration-proposals/mentoring-0007-mentor-introductions.md) and the target migration inventory. Apply the approved schema before enabling worker or clients. Apply a separate target-specific migration approval for production.
2. Give the backend signing identity access to the private `mentor-introductions/` prefix and the worker object read/write/list/delete on that prefix. Keep public ACLs and long-lived Firebase download tokens off these objects. Confirm any bucket soft-delete or retention period with the operator. New read grants expire in five minutes, upload grants in fifteen.
3. In the bucket’s existing XML API CORS policy merge the following headers into the matching rules for the actual Chat origin (production `https://chat.mlai.au`), staging origin and packaged app origin where applicable (`tauri://localhost` or `http://tauri.localhost`). Keep local dev origins scoped to the development bucket. Preserve unrelated origins, methods and headers. The existing general-purpose `configure_firebase_storage_cors` command replaces the complete rule list; inspect the current bucket policy first. For PUT, permit `Content-Type`, `x-goog-if-generation-match`, and `x-goog-content-length-range`. For GET/HEAD, allow `Range` and expose `Accept-Ranges, Content-Range, Content-Length, Content-Type`. Browser preflights use OPTIONS. Check the first matching origin/method rule. [GCS CORS behaviour](https://cloud.google.com/storage/docs/cross-origin)
4. Every deploy runs the Compose service `mentor-intro-worker` (Docker stage `mentor-media`). It runs one resource-limited encoder at a time, recovers expired claims and sweeps private objects, including accepted cleanup and erasure. Inspect queue age, expired leases, state counts and overdue cleanup with `python manage.py process_mentor_introductions --status`. Publication requires explicit approval of that version. Unapproved drafts remain private. Approved jobs survive worker restarts. The worker transcribes audio locally with the bundled multilingual Whisper base model and publishes the derivatives together. Discarding the approved draft cancels that publication.
5. In a private staging bucket, verify a signed XML PUT, preflight, wrong byte count (400), overwrite (412), full playback, captions and `Range: bytes=0-1023` (206). Exercise expiry and stale-version refresh, pause/removal and storage cleanup. Confirm both browser and packaged app origins. Keep signed links out of shell history, telemetry and test artifacts. On account erasure, rows and cues are removed and durable storage cleanup survives the cascade.

### Mentor directory statistics

Directory entries and the owner profile include `completed_sessions`, `rated_sessions`, `rating_average`, `level` and `rank_name`. The first counter includes sessions whose stored status is completed. Each eligible founder rating contributes one, two or three points for sad, neutral or happy. The aggregate uses the current rating on the completed session, excludes missing, no-show and suspected mail-scanner answers, and rounds to one decimal place. Both the rating count and average are withheld as null until three distinct founders have rated. When there is no eligible feedback the count is zero and the average is null. Neither the mentor’s owner endpoint nor the directory exposes individual votes or comments. Level and rank come from the same reviewed, published community progression used for member profiles. Unpublished or unreconciled values are null.

The owner profile and a ready invitation expose `price_options_roo` in ascending order. Session length remains a separate field. Existing clients may echo an unchanged historical price, and new selections must use one of the offered tiers.

## Mentor settings update contract

The private profile includes application_state and profile_version. Return profile_version
on partial PUT to detect stale edits. A conflict returns settings_changed. Only material
scheduling changes advance booking_revision or trigger calendar verification. Preserve
booking_revision on scheduling writes. Pausing and resuming preserve the saved meeting
policy. Enabling capture from off requires confirm_capture set to true with the required
policy. Older clients must update before enabling it. An omitted policy stays unchanged.

## Instant booking pickup and personal calendar copies

The instant flow uses `POST mentor/bookings/quote/` for a fresh check, then
`POST mentor/bookings/` to recheck conflicts and commit the hold, payment and
attempt together. A 202 response means setup is still in progress. The attempt
includes `location_type`. Resume from `GET mentor/booking-attempts/` or
`GET mentor/booking-attempts/<id>/`. Confirmed bookings move to My sessions.

The required `mentor-booking-worker` service runs `run_mentor_booking_worker`.
It checks the indexed outbox every 500 ms with up to two concurrent operations.
Only committed provisioning and reconciliation rows are eligible. No wake
message is needed. A missed poll recovers on the next tick. Scheduled discovery
retains its normal cadence and handles fallback, invitations and cleanup. Both
paths validate the selected generation and due time under the same claim lock.
Known events waiting for Meet get lookup retries after 2, 5 and 10 seconds,
then the normal 30 seconds. Unknown writes keep their original backoff.

For staging, collect INFO lines from `mentoring.booking_timing` on web, worker
and scheduler. Compare `duration_ms` distributions for availability, quote,
submit, pickup_worker, pickup_sweep, provider_provisioning, provider_reconciling
and confirmation. Quote includes its availability check. First pickup and
confirmation measure age from outbox insertion just before commit, so include
commit overhead. Keep host clocks aligned. Target first pickup below 2000 ms
separately from Google work. Check the worker health marker, backlog and
concurrency under expected load, then verify recovery with the worker paused in
a synthetic staging environment. A healthy poll alone cannot prove low latency.

`GET mentor/sessions/<uuid>/calendar.ics` downloads a private, non-cacheable
text/calendar snapshot. Only the founder and mentor of an accepted, unended
session can read it (otherwise 404 for signed-in users). Video requires a
created, validated Meet URL (409 while unavailable). Google invitation delivery
may still be pending. Times are UTC and the copy has its own stable UID. No
provider read, invitation, subscription, payment or session change occurs.
Imported copies do not receive updates and may appear beside a Google invite.
