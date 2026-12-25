# Roo coworking booking contract

## Checking in other members

Manage the roster in MLAI Chat under **Admin → Users and teams**. Roo checks
the sender's current active Points Admin role on every request. Admins,
committee members and portfolio leads may check in other people. A report-only
partner, a team assignment alone or a bootstrap ID alone cannot do so.
Removing a role blocks the next request without changing existing bookings.

Roo calls `GET /api/v1/points/admins/{slack_id}/?purpose=coworking_checkin&slack_team_id={team}`
with its dedicated service key and the signed event's sender and workspace.
The response contains only `slack_user_id`, `role` and `is_active`, or a 404
when the role cannot be verified. Both responses disable caching.
An existing Slack role record takes precedence, including deactivation.
For grants made before Slack was linked, the configured Roo workspace can
resolve an active account's `account:<profile_id>` record through its Slack ID
or a verified, unrevoked bridge link. Conflicts deny access. This lookup
does not change any identity or grant other Points permissions.

For delegated Slack bookings Roo sends `admin_slack_user_id` alongside the
attendee's `slack_user_id` on `POST /api/v1/points/coworking/book/`, including
queued retries. The backend checks current authority before a new booking
and attributes it to the requester. Self-bookings omit the admin field.
The operation identity stays tied to the attendee and date so previously
committed receipts can be recovered without charging again after a removal.
Group and profile check-ins use the same roster policy.

Release the backend before Roo so all workers recognise the requester field.
No data migration or roster import is needed.

## Coworking report access from a shared chat

`GET /api/v1/points/coworking/report/` retains existing active admin/partner
access. It also allows ordinary members requesting inside one configured Slack
chat. Set `COWORKING_REPORT_SLACK_TEAM_ID` and
`COWORKING_REPORT_SLACK_CHANNEL_ID` to the same exact workspace/channel pair
on the backend and Public Roo; empty or malformed configuration disables this
additional permission. DMs are excluded.

For this additional grant, Roo sends `slack_user_id`, `slack_team_id` and
`slack_channel_id` from its verified Slack event context, alongside the existing
`start_date` and `end_date`. The backend trusts this scope only under the strict
`ROO_API_KEY` credential, rejecting the internal and website credentials for the
channel grant. The standard report permission remains unchanged for callers
with existing admin/partner roles. Do not derive the channel from a prompt or
create partner records for this feature: it grants reports/charts only.

Roll out the backend first, then configure/release Roo. Removing either value
revokes chat access without changing existing roles. No migration is required.
Permission tests run with `scripts/test_without_database.py
roo.tests_coworking_report_access` and block database/network access.

The backend owns coworking capacity, pricing, points charging, and booking
idempotency. Roo calls `POST /api/v1/points/coworking/book/` with the Slack
member ID and requested date.

## Arcade coworking days

An unused [Arcade](mlai-arcade.md) coworking pass automatically covers the
member's next otherwise paid desk, including a discounted one. This applies to
Chat, Roo and admin check-ins. Personalised availability quotes show
`arcade_pass: true` and a cost of zero. Each date is an alternative for the
same pass. A quote does not reserve a seat or consume a prize.

The booking service checks the member, date, existing booking and capacity
before it redeems one pass against the new booking UUID in the same transaction.
The desk uses ordinary capacity (`booking_source: "points"`), records the
covered price as `original_points_cost` and records zero `points_cost` and
purchased allocation. The receipt reports `arcade_pass: true`. No wallet debit
is created. A replay returns the original booking.

Cancellation before the usual cutoff returns the same pass once. Later
cancellation does not return it. The wallet refund flag stays false and
`refund_amount` stays zero in both cases.
## Melbourne weekend and public holiday coverage

On Saturdays, Sundays, and full-day Melbourne public holidays, a member with
an active MLAI account and an active committee role can book first. Other
attendees can book once a member who meets both conditions has an active
booking for that date. An admin batch can open the day by booking a committee
attendee in the same atomic transaction. The rule runs before charging points
and applies to the Slack APIs and MLAI Chat.

When no date is supplied, `GET /api/v1/points/coworking/availability/` starts
on the current Australia/Melbourne date. The listing and all Roo booking
endpoints use the same inclusive window, from today through seven days ahead
or the configured backend limit if it is shorter. Outside that window, the
listing still returns capacity and sets `is_bookable` to false. A bookable
date still requires available capacity, any applicable committee coverage,
and enough points when the booking is made. For a known `slack_user_id`,
`is_bookable` also reflects committee coverage: an ordinary member cannot book
an uncovered restricted date, while a committee member can open it. Without a
known requester, the flag continues to describe capacity and the date window
only. Existing Roo clients use this flag for their availability indicators;
no client update or new response field is required. Availability is a snapshot;
booking rechecks coverage under the date lock before charging.

The Slack booking endpoints return HTTP 400 with `code: committee_booking_required`
and `error` when coverage is missing. On successful bookings that rely on
committee coverage, `committee_check_in_required: true` appears on the single
booking response or in the attendee's nested `booking` object in the admin
batch. The existing operation receipt preserves the flag for retries.

If the requested year is missing or the calendar file fails to load, the
backend logs the problem. Weekends and fixed-date holidays (1 January,
26 January, 25 April, 25 December, and 26 December) still require committee
coverage. Other weekdays follow the usual booking rules. A weekday substitute
or variable holiday can be missed while the fallback is active. The Django
deployment check reports missing years and fails for an invalid or unreadable file.

The [calendar refresh workflow](../.github/workflows/refresh-melbourne-holidays.yml)
runs every 1 December at 9:17 am Melbourne time. It proposes changes to
[`roo/melbourne_public_holidays.json`](../roo/melbourne_public_holidays.json)
in one PR after validating the Victorian Government iCal feed. Repeated runs
with identical dates leave the PR and branch as they are. To preview a refresh,
select **Refresh Melbourne coworking holidays** in GitHub Actions and run it
from the default branch with **publish** unchecked. Check **publish** to propose
an update. The repository must allow GitHub Actions to create pull requests.

Review the run summary for missing data, conflicts, and provisional AFL dates.
Run the workflow again once a date is confirmed in the feed, or submit a
calendar PR with the official source if the feed still differs. Keep the 2027
AFL Grand Final holiday on Friday 1 October as published by the City of Melbourne.
[Business Victoria 2026](https://business.vic.gov.au/business-information/public-holidays/victorian-public-holidays-2026) · [Business Victoria 2027](https://business.vic.gov.au/business-information/public-holidays/victorian-public-holidays-2027) · [City of Melbourne](https://whatson.melbourne.vic.gov.au/article/whats-open-on-the-grand-final-public-holiday-long-weekend)

## Roo group check-ins

`POST /api/v1/points/coworking/book-many/` accepts `target_user_keys` for
groups that include verified MLAI Chat profiles. A key is either a Slack user
ID or `profile:<MLAI profile UUID>`. Send this field on its own in place of
`target_slack_user_ids`, which remains available to existing Slack-only clients.
The endpoint requires Roo's service credential and a full Points Admin for a
new group booking.

The backend resolves every key to an active MLAI account before booking the
group. Unknown accounts and two different keys for the same account reject the
whole request. A committee attendee can open the day using either kind of key.
Bookings, points debits, and the operation receipt commit together. Reuse the
same `operation_id` and target list when retrying. Result rows and per-attendee
errors use `slack_user_id` or `profile_id` according to the submitted key.

Release the backend before Roo. This group API serves Roo commands, including
commands in bridged MLAI Chat. The browser's **Book today** button continues to
book the signed-in member individually.

## Slack account resolution

The booking endpoint resolves identity in this order:

1. Use an MLAI account already linked to the supplied Slack member ID.
2. If none is linked, fetch that exact member's profile from the configured
   MLAI Slack workspace.
3. If the profile contains an email matching an existing MLAI account that is
   not linked to another Slack identity, persist the link and continue the
   booking against that account and its existing Roo Points balance.

The endpoint never creates an MLAI account during booking and never moves an
account from one Slack identity to another. Bot, deleted, mismatched, or
email-less profiles fail closed. A failed Slack lookup returns retryable code
`slack_identity_unavailable`; a verified profile without a safe existing match
returns terminal code `slack_account_not_linked`.

An account created earlier by a Points Admin award is already bound to the
target Slack member ID, even when it uses a placeholder email and the member
has never run `link`. Coworking booking reuses that points owner directly and
charges its existing balance. It does not require email linking or create a
second account.

Roo's self-service `link` command starts a short-lived, one-time capability with
`POST /api/v1/users/slack-founder-link/start/` using Roo's dedicated service
key and the actor from the verified Slack event. Roo delivers the capability
only in a direct message. The member signs in to Founder Tools to preview and
complete the link, so email matching is not an ownership authority. Creating a
fresh request invalidates older unused capabilities; completed capabilities are
single-use. Existing direct or explicit ownership conflicts fail closed rather
than silently moving either identity.

Linking is a durable identity update. If linking succeeds but the booking is
rejected (for example, because the account has insufficient points), a later
retry reuses the link. The booking service's existing per-user/date idempotency
key ensures a response-loss retry does not charge the account twice.

## Cancellation

Roo calls `POST /api/v1/points/coworking/cancel/` with `slack_user_id` and the
immutable `booking_id`. The owner or an active Points Admin can cancel. A
points booking cancelled before the refund cutoff is refunded once, and a
repeat call on a cancelled booking returns it unchanged with
`already_cancelled: true`.

On weekends and Melbourne public holidays, the last active booked committee
member cannot cancel while other members remain booked for the same
date. This applies to today and future dates, including admin cancellations
on the committee member's behalf and members without Slack accounts. The
backend checks under the same date lock used by booking, before changing the
booking, returning a pass, or refunding points.

A blocked cancellation returns HTTP 409 with
`code: "last_committee_cancellation_blocked"` and an `error` explaining:

1. Arrange for another active committee member to book the same date using
   their own account, then retry cancellation once their booking is confirmed.
2. If nobody can open, post in `#cowork-and-chill-melbourne` that access cannot
   be provided for that date, and privately notify affected attendees before
   they travel. Ask everyone to cancel their own booking.
3. Once all other bookings for that date have been cancelled, retry cancellation.

The message makes clear that the committee booking stays active and its Roo
points remain committed until cancellation succeeds. Posting a notice alone
does not unlock cancellation. Refunds follow the existing cutoff rules; gaining
the ability to cancel does not extend the refund window.

A replacement must have an active booking and an active committee role on an
active MLAI account. A promise to cover, a booking on another date, or an
inactive/cancelled replacement does not qualify. Once a replacement books, the
original committee member can retry cancellation under the normal refund rules.
Cancellation also remains available when no other bookings remain, on
normal weekdays, or for past dates. An ordinary attendee's cancellation is not
blocked by this committee rule. An uncancelled attendee booking still counts
if the attendee's account is inactive; a Points Admin can cancel it on their
behalf. Replacement cover still requires an active account.

The backend verifies booking state only. It does not record or require proof
of replacement requests, channel posts, private notifications, or organiser
approval. Committee members follow the instructions themselves; the backend
does not send those notifications or automatically cancel attendees' bookings.

A rejected cancellation sends no channel announcements, attendee DMs, committee
follow-up DMs, or emails: nobody has cancelled and access coverage is unchanged.
Clients should display the API error instead of confirming cancellation. The
previous access-gap notifications and failed-delivery summaries are removed.

Bookings from the retired free-day pilot (`booking_source` other than
`points`) cost nothing and stay as attendance history. Cancelling an active one
returns HTTP 409 with `code: "historical_booking"` and a plain `error` message,
and changes nothing. An already-cancelled one still returns unchanged. These
bookings keep counting as coworking days in reports and Member Progress.

## Paid booking provenance

Every booking now records its purchased/earned split
(`purchased_points_cost_microroo`) when it is made. Older future bookings may
not have one. The read-only audit finds them, together with Roo migration
identity problems:

```bash
python manage.py audit_roo_migrations
```

It reads migration records, schema markers, and `roo_coworkingbooking`; it
never repairs data or applies migrations. Historical colliding identities need
`--attestation-file` tied to the report fingerprint. An unsafe result needs an
operator review, not an edit to an applied migration.

For each reported booking, an operator records the audited split. Without
`--commit` the command only validates and reports. Running it against a
persistent environment needs its own explicit operational approval.

```bash
python manage.py reconcile_coworking_provenance \
  --booking-id <uuid> \
  --purchased-microroo <exact-value> \
  --reviewed-by <operator-identity>
```

It handles paid points bookings only and never infers an allocation.

## Roo-Founder Tools account-link API

All four endpoints return `Cache-Control: no-store` and `Pragma: no-cache`.
Tokens are opaque 43-character URL-safe bearer capabilities. Clients must not
log them or forward them to any endpoint other than `preview` or `complete`.

### Start a link

`POST /api/v1/users/slack-founder-link/start/` requires Roo's strict service
API key and does not accept browser authentication. The request body is
`{"slack_user_id": "U123..."}`.

- `201`: `{"status":"link_required","link_url":"https://mlai.au/founder-tools/link-roo?token=...","expires_at":"<ISO-8601>"}`
- `200`: `{"status":"already_linked"}`
- `400 invalid_request`: `slack_user_id` was omitted
- `404 slack_user_not_found`: the verified Slack identity has no usable MLAI account
- `409 link_conflict`: an account already belongs to a different connection
- `429 link_rate_limited`: includes `retry_after_seconds` and `Retry-After`
- `503 slack_identity_unavailable`: Slack identity verification was unavailable

Creating a successful new request invalidates the actor's older unused
requests. It does not invalidate a completed connection.

### Verify deployment compatibility

`GET /api/v1/users/slack-founder-link/health/` requires Roo's strict service
API key and returns `200 {"status":"ok","contract":"slack-founder-link-v1"}`.
It performs no identity lookup or mutation. Roo deployment must verify this
exact contract before enabling the user-facing linking action.

### Read connection status

`GET /api/v1/users/slack-founder-link/status/` requires the normal authenticated
Founder Tools browser session. It returns no raw Slack identifier:

```json
{
  "status": "connected",
  "connection_type": "explicit",
  "can_link_separate_account": false,
  "slack_display_name": "Display name",
  "verified_at": "<ISO-8601 or null>"
}
```

`status` is `connected` or `not_connected`; `connection_type` is `explicit`,
`direct`, or `null`.

### Preview a capability

`POST /api/v1/users/slack-founder-link/preview/` requires the authenticated
Founder Tools browser session and body `{"token":"..."}`. A successful `200`
returns `status` (`ready`, `already_linked`, or `already_connected`),
`slack_display_name`, and `expires_at`. Preview never consumes the capability.

### Complete a capability

`POST /api/v1/users/slack-founder-link/complete/` uses the same authentication
and request body as preview. It returns `201 {"status":"linked"}` when it
creates the verified connection, or `200` with `already_linked` or
`already_connected` for an idempotent existing connection. Successful
completion consumes the capability and records the authenticated Founder Tools
user that consumed it.

Preview and complete share these terminal errors:

- `400 invalid_token`: malformed, unknown, or invalidated capability
- `409 token_already_used`: includes boolean
  `connection_matches_requesting_user`; only `true` permits the browser to
  present the prior completion as belonging to the current user
- `409 link_conflict`: either identity belongs to another verified connection
- `410 expired_token`: capability expired before completion

Clients must treat unrecognised success bodies as commit-uncertain and verify
status before attempting another completion.

## Private admin booking snapshot

`GET /api/v1/points/coworking/bookings-for-date/?slack_user_id=U123&date=2026-09-21`
requires the dedicated Roo service key (`HasStrictRooApiKey`) and the existing
full Points Admin policy: active admin, committee, or portfolio lead, plus
configured bootstrap admins. Partner/report-only access does not grant access.
Roo supplies the actor from a signed Slack mention event, not user-entered arguments.

The strict `YYYY-MM-DD` date is required. A successful response is:

```json
{"date":"2026-09-21","count":1,"people":[{"user_id":"42","name":"Alice Smith"}]}
```

The list includes active bookings from every booking source, excludes cancelled
bookings, counts each user once, and sorts by name then user ID. Missing names
use `Member <id>`; email, cost, and ledger data are not included. Empty dates
return count zero and an empty list. Success responses use `Cache-Control:
private, no-store`. Invalid input returns 400 and non-admin actors return 403;
invalid service credentials are rejected by the existing permission layer.

This read-only endpoint supports `@Roo coworking-today [YYYY-MM-DD]` in Roo and is
independent of the existing `/coworking/report/` endpoint. It reports bookings,
not physical arrival or presence. No schema change is required.
