# Roo awards to MLAI members without Slack

Manual awards can address an existing MLAI Chat profile directly. The wallet
remains `PointsAccount.user`; an unlinked recipient never creates a Slack
placeholder or requires Slack lookup.

`POST /api/v1/points/admin/award/` retains its Roo service authentication and
linked full Points Admin requirement. Submit exactly one of `target_slack_id`
and `target_profile_id`. Profile IDs are the public `community_chat_profile_id`
UUID, not an email, display name, device key or numeric user ID.

```json
{
  "admin_slack_id": "UADMIN",
  "target_profile_id": "00000000-0000-4000-8000-000000000002",
  "points": 4,
  "reason": "Helping at the community event",
  "idempotency_key": "roo-chat-award:verified-source-event:canonical-profile-uuid"
}
```

Profile awards require a stable `idempotency_key` of at most 200 characters.
The backend scopes operations to the configured community and canonical
administrator. Replaying an operation returns its ledger entry; changing the
canonical recipient, points or reason returns HTTP 409. A later Slack link to
the same recipient does not create a second wallet or change operation identity.
Legacy Slack callers may omit the operation key during the compatibility period.

Responses include `success`, `ledger_id`, `created`, `replayed`, `new_balance`
and a `recipient` object containing `kind: mlai_profile`, `profile_id`,
`display_name` and nullable `slack_user_id`. An HTTP 200 response must have
`success: true` before a caller reports an award. Balances belong in private
member surfaces, not public channel confirmations.

Canonical account rows are locked in primary-key order, before Points Admin,
device and wallet rows. The operation revalidates the current actor identity,
recipient account/device and full admin role. Positive awards compare canonical
accounts to prevent self-awards through aliases. The administrator's role row
serializes allowance checks and credits, including simultaneous commands.
Duplicate operations are checked before their already-consumed allowance.

For a Chat command, the authenticated bridge actor handoff supplies the verified
human and explicit native recipients. See [the bridge contract](mlai-chat-bridge-contract.md).
The model cannot supply recipient identities or the source operation key.
Release this backend contract before the matching Roo and client changes.

## Manual awards for thread replies

For a tagged thread award, Roo reads Slack replies through the command timestamp.
It resolves each app-attributed public Chat reply using the existing Roo-key
protected bridge actor endpoint with `purpose=thread_award_recipient`. The
response echoes the exact workspace, channel, parent, message and sender. It
includes the canonical author profile, display name and optional Slack alias.
Lookup requires an active public channel mapping, verified account, matching
acknowledged delivery and applicable consent. It does not require a Slack
identity for a Chat-only author. The response carries no message body or
authority to issue commands as the author.

Roo submits `roo-thread-award:<64 lowercase hex characters>` as the command
key. The backend also scopes this reserved key to the recipient's locked
canonical account. This admits distinct commenters and collapses the same
person across Slack and profile selectors, including retries after a link
change. Other manual award keys retain their existing single-recipient conflict
behavior. Deploy this backend before enabling the matching Roo code.
No schema changes are needed.

## Community post rewards

The strict Roo credential can select a canonical profile on the system
award endpoint for two additional purposes. Both require a verified active
account and current consent.

* A meme award uses reason `Top-rated meme in #random-and-memes`, one of
  1, 2, 3, 4 or 10 points and an operation key of
  `meme:chat:<slack-ts>:<transport-sender>:<chat-event-id>`. The backend
  rechecks the [verified public post](mlai-chat-bridge-contract.md#public-roo-observations-and-meme-images),
  matching author, room and eligible images. It derives the same ledger
  key as the Slack root. Roo owns the score and duplicate-image checks.
* Support of an approved Slack event-photo post uses exactly two points,
  reason `MLAI event photo engagement` and
  `event-photo:<post-digest>:engagement:profile:<profile-uuid>`. Public Roo
  owns the review receipt. The backend serializes on the member and reuses
  any prior engagement key for that post and account across Slack aliases.
  This does not grant photo approval or the six-point poster award.

These paths require no schema changes. The backend must precede the Roo
release. The [database-free reward tests](../roo/tests_system_rewards_unit.py)
exercise the API, key derivation and rejection cases.

## Native introduction rewards

The existing Volunteer receipt pipeline can credit a Chat-only account without
passing through Slack's bot-excluding introduction listener. Enable only this
action with:

```dotenv
COMMUNITY_CHAT_VOLUNTEER_ENABLED=true
COMMUNITY_CHAT_VOLUNTEER_AWARDS_ENABLED=false
COMMUNITY_CHAT_VOLUNTEER_INTRO_REWARDS_ENABLED=true
COMMUNITY_CHAT_VOLUNTEER_INTRO_ACTIVE_FROM=2026-10-25T00:00:00Z
```

The boundary above is an example, not a production activation instruction.
Configure the verified public `start_here` channel in
`COMMUNITY_CHAT_VOLUNTEER_CHANNELS`, retaining the existing help-channel mapping.
The Chat deployment's separate intro receipt collector must use the same approved
activation boundary, its own cursor/volume and only the introduction channel.
Neither changing a help-channel cursor nor enabling unrelated rewards is needed.
An empty, malformed, naive or future activation boundary cannot pay an earlier
post. The global awards flag continues to support the existing full programme.

Native introduction eligibility deliberately retains the existing objective
receipt policy: a verified member's original, nonempty, top-level post in the
configured introduction channel. This path does not call an AI classifier.
Threads, edits, imported echoes, revoked devices and other channels are excluded
by source normalization and admission. Admission also proves that the current
canonical author owned the verified device at the signed post's time. Delayed
receipts, ambiguous ownership changes within one timestamp second and missing
verification timestamps cannot credit a later owner of the same key.
Slack's existing introduction classifier
continues to apply to native Slack posts.

The reward is four Roo once per canonical member. Native receipts and the
legacy Slack first-contact award share the member lock and recognition outcome.
Adding another device or a Slack link does not pay again. Pending recognition
can be completed by an eligible first-contact award without creating another
once-only outcome; explicit review decisions are preserved.

Deploy compatible backend, Roo and client changes before activating the scoped
collector and gate. Historical recovery must use the original verified public
introduction and a bounded reviewed replay, after checking existing ledger and
recognition records. Do not issue an unrelated manual credit and then replay
the automatic introduction later.

## Native startup support and useful answers

Native support uses a separate `COMMUNITY_CHAT_VOLUNTEER_BOOST_REWARDS_ENABLED`
gate and explicit aware `COMMUNITY_CHAT_VOLUNTEER_BOOST_ACTIVE_FROM` boundary.
Configure `boost_startup` alongside existing `help` and `start_here` channel IDs.
Keep general awards and milestone bonuses unchanged. Set the explicitly reviewed
positive reaction list in `COMMUNITY_CHAT_VOLUNTEER_LIKE_REACTIONS`; an empty list
means no reaction qualifies. A literal native `done`, `boosted`, `liked` or `shared`
reply also qualifies. One canonical member receives two Roo once per root post,
across reactions, confirmations, devices, later Slack linking and existing Roo
link-love awards. Native-only accounting does not call AI or require AI consent.

Imported Slack roots require the exact stored public channel/message link and a
completed create delivery. A bridge tag or a bridge signing key alone grants no
authority. Self-support checks compare canonical Slack aliases. Native answer
rewards on imported questions similarly require the currently verified original
questioner's useful mark; the bridge key never acts as that questioner. Source-time
device ownership is checked for native actors, answers and native questions.
Reviewed, withdrawn and reversed outcomes remain intact on automatic retries.

The Chat startup collector uses a separate durable cursor and activation instant.
Historical repairs must be an independently reviewed, source-backed finite batch;
never rewind the advice or prospective startup cursor. Record its source proof,
prior ledger aliases, exact delta and resulting ledger IDs. The original Abraham
two-point replay is part of historical recovery, never an extra entitlement.

## Verification

`roo.tests_manual_awards` covers real wallet credits without Slack, private
balance reads, changed-payload conflicts, stale account snapshots, role and
allowance checks, legacy compatibility and PostgreSQL concurrency.
`integrations.tests_bridge_roo_actor_database` covers acknowledged member
posting and current device/grant/recipient revocation. Volunteer and intro
handoff suites verify action-specific activation and cross-platform deduplication.

These suites require an approved disposable migration plan; no schema changes
are introduced by this feature. Never run them against production data.

Older receipt formats without original target times retry with `409 source_time_required`
when a referenced signing key has changed account owners. The updated collector
supplies the original timestamp; its replacement owner never inherits the award.

Fixed two-point link-love ledger entries also classify contribution progress
before a native receipt arrives. Starting member history before either route
pays keeps new accounts known; mirroring the same ledger never counts it twice.
Existing withdrawals and corrections remain enforced across both routes.


## Roo Points channel

The signed-in Chat clients read and update `/api/v1/community-chat/account/roo-points-mute/`.
An account with no saved setting reads as muted. A normal PUT with boolean
`muted` persists the member's choice. A PUT with `initialize: true` preserves
an earlier explicit account choice when importing an older device preference.
The endpoint applies the existing account and device session checks.

Public Roo requests durable Slack confirmations for rooms authorized for public
mirroring. Approval writes one ledger entry and queues the confirmation in the
same transaction. The public Roo runtime claims the confirmation using its own
service key. On a retry it checks the bridge receipt or Slack thread for the
original Roo message before posting again. The celebration waits for that
approval to arrive in the original Chat thread, then Roo posts the same text
and mention as a new #roo-points thread.

Apply the approved `roo.0048_roo_points_channel` and
`roo.0049_roo_points_mute_preference` migrations before enabling this rollout.
Provision the channel with its fixed ID, enroll the dedicated ordinary Roo
relay signer and install its hex key in the worker-only `.roo-points-worker.env`
with mode 0600 on the backend host. Set the repository variable
`ROO_POINTS_NATIVE_ACTIVE_FROM`; every backend release runs the worker and
fails if the key or timestamp is missing. The timestamp is a Unix time that
remains fixed between releases.

### Approval reactions in mirrored rooms

In a shared public room, an admin can add ✅ or ✔️ to either copy of Roo’s pending
summary. The backend matches the exact message link and checks the original
reactor. A Chat reaction uses the verified device owner even when the Slack
bridge posts the tick as a bot. A Slack reaction on a mirrored native summary
requires a live authenticated Slack event. Importing reaction history does
not award points. Both paths lock the pending request before crediting it.

Approval uses the current full Points Admin role (admin, committee or portfolio
lead), including a Slack-keyed grant and an account granted the role before it
connected Slack. A partner role remains report-only. Public Roo delivers the
thread confirmation independently of level-up celebrations.


## Native boosts and event recaps

The Chat relay authenticates native root admissions with its boost service
token. Regular boosts cost 8 Roo Points or 4 with an approved monthly update.
The signed event ID remains the payment key. Replies are free.

With `COMMUNITY_CHAT_BOOST_RECAPS_ENABLED` and Volunteer enabled, a member
starts a new message with `Event recap:` and includes a link to their own
social post. Submission puts the exact draft in the first-party Volunteer
review queue. An active Points Admin checks that the draft is a first-person
recap of an MLAI-hosted event from the past 60 days. The reviewer sees the text
in Volunteer. The member sends the same text after approval, within seven days.
Only the first admitted publish is free. The relay's authenticated callback
awards 6 Roo Points once Chat stores the post. If publication fails and the
relay confirms the post was never stored, the member can retry their approved
draft with a new event ID.

Enable the Roo native Slack-route lookup before enforcing native admissions.
The existing consent checks still decide whether Chat can mirror a post into
Slack. The read-only route API gives Roo the source decision for an exact Slack
root or tells Roo to wait for an outstanding bridge link.

## Mobile Roo Points wallet

`GET /api/v1/community-chat/home/` returns one member's wallet in `points`.
Home, Profile, My Startup, tools, bookings and rewards share one spendable
balance. A member with 80 earned points and 20 store points can spend 100
points anywhere they meet the reward's usual access requirements. A pending
10-point event booking leaves 90 available for any other use.

| Field | Meaning |
| --- | --- |
| `available_microroo` | Exact available points in millionths of a Roo Point |
| `balance` | Whole points available now, rounded down |
| `perks_available_microroo`, `tools_available_microroo` | Compatibility aliases of `available_microroo`. Never add these together. |
| `tools_paused` | Always false, retained for installed clients |
| `lifetime_earned`, `lifetime_spent` | Whole-point activity totals |

The service combines earned and web top-up funds with store purchases, nets
outstanding store refund debt once, and subtracts coding and event holds.
A settlement may release only its own hold. A spend rechecks that amount under
lock, then records the store, web and earned portions so cancellation can
restore the original funding. Older bookings use their saved allocation when
the ledger lacks one. A reversed purchase never grants lifetime earnings.
All earned points count towards the member's level. Purchases, spending,
refunds and transfers do not advance it. See [level history](volunteer-api.md)
for reviewed openings and corrections.

Install the backend before clients that advertise universal spending. Existing
wallets require no data conversion. Store catalogue responses still expose
purchase accounting fields for receipt synchronisation. Never add them to
Home. Review [Apple's payment rules](https://developer.apple.com/app-store/review/guidelines/#business)
and [Google Play's payments policy](https://support.google.com/googleplay/android-developer/answer/9858738)
before enabling store-funded redemptions for physical goods or services.

## Personal wallet activity in My Startup

`GET /api/v1/my-startup/points/me/activity/` uses the same Chat session as
the balance read and the normal My Startup read throttle. The signed-in
account owns the history across startups. Send an empty company hint as for
the balance read. Supplied company IDs must pass the same ownership checks
and cannot select another wallet. Responses are private and have no browser cache.

`filter` accepts `all` (default), `earned` and `spent`. The first page contains
up to five posted changes. Pass the opaque `next_cursor` as `cursor` with the
same filter for up to ten older changes, ordered by timestamp then ID descending.
A null cursor ends the list. An invalid filter or cursor returns HTTP 400.

```json
{
  "results": [{
    "id": "42",
    "occurred_at": "2026-12-15T01:00:00+00:00",
    "category": "spent",
    "title": "Kimi coding",
    "amount_roo": "-0.125000",
    "digital_roo": "-0.050000"
  }],
  "next_cursor": null
}
```

The optional signed digital amount is already included in the row total.
The full amount affects the shared balance. The all filter also
shows purchased, refunded, adjusted and transfer rows. Holds are visible
separately as `reserved_roo` on the balance endpoint. The history excludes
pending purchases and changes that moved no points.
