# MLAI Chat coworking booking

The channel guide’s **Book today** button books the authenticated member directly
through `GET` / `POST /api/v1/community-chat/coworking/today/`. Flutter and
React show a loader during the write and a green **Booked for today** button
only after receiving a confirmed booking receipt. Errors stay retryable.

This is an account API facade over `roo.services.CoworkingService.book`;
capacity, discounts, points debits and per-member/date duplicate protection stay
in the existing Roo domain service. It uses the member’s MLAI points account,
requires a Community Chat account session, and accepts no target identity.
Neither a Slack connection nor a Roo bot/service credential is required. The
existing authenticated account transport enforces native bearer sessions and
browser cookie origin checks. Responses are private and never cached by HTTP.

`GET` returns the member’s existing active booking, or their current points cost:

```json
{
  "date": "2026-09-11",
  "status": "available",
  "booking_id": null,
  "points_cost": 8,
  "resets_at": "2026-09-12T00:00:00+10:00"
}
```

`available` means the member has not booked. Capacity is checked atomically
when booking. `POST` sends `{"date":"2026-09-11","expected_points_cost":8}`.
When an [Arcade pass](coworking-booking.md#arcade-coworking-days) covers
the desk, the quote and confirmed booking include `arcade_pass: true` and
`points_cost: 0`. The client sends that zero as `expected_points_cost`.
A higher current price returns 409 `booking_price_changed` without charging.
Refresh the quote and let the member decide again. Older clients can omit the
price. A successful write returns the same
shape with `status: "booked"` and the persisted `booking_id` (201 for creation,
200 for an existing booking). Cost is the actual charged amount. `409` returns
`code` and `detail` for insufficient points, unavailable capacity, or a stale
date. The date is determined in Australia/Melbourne, including daylight saving.
An old date cannot silently book the next day after a timeout at midnight.

On a weekend or full-day Melbourne public holiday, `POST` may return `409`
with `code: committee_booking_required` and an explanation in `detail`.
A newly created booking that relies on committee coverage includes
`committee_check_in_required: true` in the receipt. Clients can use that flag
to show an arrival reminder. If holiday data is unavailable, weekends and
fixed-date holidays still require committee coverage. Other weekdays use the
usual booking rules. See the [coworking booking policy](coworking-booking.md#melbourne-weekend-and-public-holiday-coverage).

Clients read the receipt again when reopening the channel, returning to the
app, or after an uncertain write response. The success state expires at the
server’s next Melbourne midnight. A write failure never becomes green merely
because a message was delivered.

Release the backend endpoint before releasing these clients. No new schema or
migration is needed. No live booking or deployment was performed for this
change. Local validation uses `community_chat.tests.test_coworking_unit`, a
standalone unittest suite with dummy database settings, mocked domain calls and
real DRF dispatch. It does not execute migrations or prove SQL locking/token
validation; those remain covered by the existing integration suites.

## Channel notice after a Chat booking

When `POST` creates a booking (201, not a repeat 200), the backend posts one
best-effort notice into the Slack coworking channel mirrored to Chat's
`cowork-and-chill-melbourne`, after the booking commits:
"`<name>` is booked in for coworking today." plus the no-food reminder. Linked
members are shown as a Slack mention; Chat-only members by account name. It is
sent by Public Roo's bot token without a Roo mention, so Roo never acts on it.
A failed notice is logged (`coworking_announce_failed`) and never changes the
booking or the receipt. Kill switch: `COMMUNITY_CHAT_COWORKING_ANNOUNCE_ENABLED`
(default true). Code: `community_chat/coworking_announcement.py`.

## Roo requests from Chat members without Slack

Roo acts only for a member it can tie to a Slack user. `GET community-chat/home/`
returns `roo_requests`: `ready`, `slack_not_linked`, `ai_sharing_off`, or `null`
when Public Roo is not configured (`community_chat/roo_readiness.py`). Chat uses
it to warn before sending an `@Roo` message that Roo would refuse.

The Roo actor lookup (`GET integrations/bridge/roo/actor`) answers
`403 bridge_actor_slack_unlinked` for a genuine bot-mode delivery by a verified
MLAI account that has no Slack identity link. It is raised only after every
delivery check has passed, and grants nothing; Public Roo uses it to reply once
in the thread explaining how to fix it. Every other refusal keeps its old code.
Release Public Roo's support for this code before this backend change.

## Admin check-in of members without Slack

A full Points Admin can check in a Chat-only member from MLAI Chat, for example
`@Roo book in @Isaak`, choosing both names from the mention list. The member's
mention is an MLAI profile selection, so the verified bridge context gives Roo
the recipient's canonical profile ID and no Slack ID. Roo then calls
`POST roo/coworking/book/` with `admin_slack_user_id`, `target_profile_id` and
`date` (optional `slack_channel_id` and `operation_id`) instead of
`slack_user_id`.

Unlike Slack-ID bookings, which Roo gates, this backend path checks
`is_points_admin(admin_slack_user_id)` itself and returns
`403 points_admin_required` otherwise. An unknown or inactive profile returns
`400 target_profile_unknown`. Dates run from today to 7 days ahead. The booking,
points debit and operation receipt reuse the Slack-ID path, so a repeated
`operation_id` replays rather than double-charging. A fresh booking's response
includes `points_balance`, the member's balance after the debit, so Roo can show
it without a Slack ID; a replay omits it rather than report a stale value. Model-extracted names are
never accepted as targets. No schema change or migration is needed.

## Legacy chat-message handoff

Older clients can still submit the signed message
`@Roo please book me a coworking desk for today.` in
`cowork-and-chill-melbourne` (`b2566a10-c26c-5bae-a362-051254af85ea`).
That path shows “Request sent” and leaves confirmation to Roo. The handoff
feature flag in Home continues to describe this older path.

When there is no valid native `COMMUNITY_CHAT_ROO_PUBLIC_KEY`, the public bridge
worker recognises that exact top-level create command in that exact mapped
channel. Edits, thread replies, other channels and other message text use the
existing bridge behavior. The worker resolves the signed sender through the
existing verified MLAI account/device-to-Slack identity link. A client-supplied
Slack user ID is never accepted.

This AI route requires current consent to the configured provider disclosure,
including for older clients. Key-only legacy identities cannot grant account
consent. The worker rechecks consent and the signed device's current account
identity under the account lock before each external send. Withdrawal, account
deactivation, revoked identity/device links, or a changed disclosure block queued
work before it sends. The Home handoff flag is also false without consent.
The direct `coworking/today/` endpoint above does not use AI and is unaffected.

The worker posts the attributed Slack root, checkpoints its message mapping,
and calls Public Roo's authenticated `/api/mention` with the verified member,
Slack channel, root thread timestamp, `post_reply: true`, and a stable UUID.
The text uses Roo's existing `Please book me in on YYYY-MM-DD.` shortcut, with
the Melbourne date frozen from the durable delivery's creation time. Public Roo
uses the normal coworking workflow and posts its own reply into that thread;
the existing Slack bridge brings that reply back to MLAI Chat.

Retries reuse the stored root and request UUID, without resetting deletion
markers. They retain the original date across midnight. Booking duplication is
also governed by Roo's existing member/date booking intent and backend booking
checks. A Slack reply failure remains retryable; neither service reports it as
delivered. This is not a general agent-creation endpoint.

## Legacy handoff rollout

The consent guard uses `community_chat.0011_account_privacy_controls`; this change
adds no migration, message backfill or production repair. The specific migration
was approved for disposable local tests, not production. This document describes
the code contract, not evidence of a live deployment.

1. Release the Public Roo change that supports `post_reply` and configure its
   `INTERNAL_MENTION_API_KEY`. Keep this credential separate from Admin Roo.
2. Release the backend change, setting `ROO_SERVICE_URL` to that Public Roo
   service and `ROO_INTERNAL_MENTION_API_KEY` to the matching service secret.
   Do not copy secrets into this document, tests or PRs.
3. Ensure the existing public coworking bridge mapping is enabled and the
   member has an unrevoked verified Slack identity link.
4. Release the MLAI Chat clients. `GET community-chat/home/` advertises
   `feature_flags.coworking_booking: true` only when the service configuration,
   enabled mapping, caller's verified Slack identity and current AI consent are
   present. Configure only verified provider disclosures. This flag
   is configuration readiness, not a live Roo health probe. The normal native
   Roo path remains available when its valid public key is configured.
5. After explicit authorization for a live booking, verify that one click
   produces one attributed Slack root and Roo's confirmation in the same chat.

Deployments, configuration changes and real bookings require explicit user
authorization under the repository's AGENTS.md. No live booking was used in
local verification. Removing the backend handoff secret disables capability
advertisement; already queued deliveries can still be inspected normally.

## Legacy handoff verification

`integrations.tests_coworking_handoff` covers configuration and caller identity,
exact command scope, fixed booking dates, service authentication, reply
acknowledgement, root reuse, child wakeup and preservation of deleted links. It
also covers absent/withdrawn/stale consent, provider changes, revoked devices and
links, inactive accounts, key-only identities, and withdrawal between the Slack
root and Roo call. Local database tests use the specifically approved privacy
migration closure in a disposable database. The PostgreSQL concurrency test
holds each external send open, verifies that withdrawal waits on the account
lock, and then verifies that a retry cannot send after withdrawal completes.
That test is included in CI's privacy-boundary PostgreSQL job.

## Check a founder's ABR verification

For a registered startup missing verification, run
`python manage.py backfill_company_acn --company-id <company-uuid>` to check
its saved ABN against the Australian Business Register. Use the Founder Tools
company UUID. Add `--commit` to save a successful result for that company.
A verified sole trader can qualify for the coworking discount without an ACN.
