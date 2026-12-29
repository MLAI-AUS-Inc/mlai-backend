# Chat administration contract

`community_chat.Moderator` is a chat-only appointment with a unique user,
active flag and timestamps. It must not be represented as a PointsAdmin or a
Django staff account. Explicit `community_chat.ChatRole` appointments grant
`owner` (Superadmin) and `admin` authority. PointsAdmin, committee, staff and
Django superuser status do not implicitly grant Chat administration.

A conditional database constraint permits at most one owner. The owner alone
appoints/demotes admins. Admins manage ordinary members and moderators but cannot
change a fellow admin's or owner's access. Appointments cover every verified,
non-revoked installation. Owner account/Chat deletion requires ownership transfer.

Account endpoints use CommunityChatAccountAuthentication and require a verified
binding matching the session's user, public key and installation. A stale
session cannot inherit a different account's role after key reassignment.
All paths below are relative to `/api/v1/community-chat/`:

- `GET permissions/`: exact device key, configured relay URL, role and capability
  booleans. Requires a verified non-revoked device and active user for privileges.
- `POST member-roles/`: admin-only enrichment for up to 200 verified keys;
  returns only a public-key-to-role map.
- `POST moderators/<public_key>/`: body `{"enabled": true|false}`. Chat admins
  can appoint or disable a Moderator for the account owning the verified key.
  Self/administrator appointments are protected. Changes are in Django LogEntry.
- `POST admins/<public_key>/`: body `{"enabled": true|false}`. Only a verified
  owner installation can appoint/demote an admin. Self/owner changes are refused.
  Account locks serialize appointments with restrictions; actor authority is
  rechecked after locking. Changes are recorded in Django LogEntry.
- `POST account-bans/`: body `{"public_key": "<verified-key>", "reason": "optional"}`.
  Admin-only account-wide denial, preserving the account and canonical email.
  Self, staff and owner targets are protected; only owner can restrict admins.
  Returns a ban record;
  HTTP 202 and `revocation_pending: true` mean account authentication is blocked
  but Chat device revocation is still retrying. HTTP 200 confirms that cleanup.
- `GET account-bans/?after=<id>`: admin-only active bans, including retained email,
  name, reason and revocation status. Returns at most 100 `bans` and a `next` ID
  (null when complete). Responses use `Cache-Control: no-store`.
- `POST account-bans/<id>/`: body `{"enabled": false}` lifts a ban after device
  revocation completes. It does not revive old sessions, imports or devices.
- `GET relay-roles/<public_key>/`: read-only service lookup returning role,
  key, relay URL and `protection_role`. The latter only denies peer changes to
  administrator targets, including revoked installations; it never grants actor
  authority. A current key binding supersedes historical ownership.
  Requires `Bearer COMMUNITY_CHAT_ROLE_SERVICE_TOKEN`, an
  independent secret of at least 32 bytes; defaults to disabled. Unknown,
  pending, revoked and inactive account/device bindings resolve to `member`.
  With `?include=progress` the response also has `level` (the v6 level, or
  `null` when unknown) and `badges` (sorted awarded badge ids), sent only to
  the relay and only when it asks, and only while
  `COMMUNITY_CHAT_VOLUNTEER_RELAY_PROGRESS_ENABLED` is on (otherwise `null` and
  `[]`). The `message_delete` option is described below.
  Any other `include` value is a 400 `invalid_include`. Without
  `include` the response is unchanged. Unknown, revoked and inactive bindings
  get `level: null, badges: []`.

The Chat relay accepts `owner`, `admin`, `moderator` and `member`, pins its
authority service to one tenant host, rechecks each
privileged action and fails closed on service errors. No role sync writes to the
relay membership table are required, so the existing member-only bootstrap and
device revocation boundary remains intact. Native relay ownership cannot override
managed account authority. Account permissions are never
accepted from caller-controlled profile metadata or client-supplied role tags.

Migration `0014_chat_roles` creates only ChatRole, its unique account binding,
valid-role check and single-owner constraint. The user approved its creation and
disposable local database testing on 2026-10-05. It was generated with Django's
migration builder; production execution is separate.
Provision the reviewed roster by exact account IDs with `bootstrap_chat_roles`:
`--owner-user-id`, repeated `--admin-user-id`, and `--apply` only after inspecting
the default preview. It requires active accounts with verified installations,
refuses conflicting existing appointments, and does not modify Roo/staff flags.
Future `transfer_chat_owner` operations require both the expected current owner
ID and the new owner's ID; preview first, then `--apply`. The atomic, audited
transfer leaves exactly one owner. No production migration or provisioning has
been performed for this change.

`scripts/test_chat_roles_disposable.py` replays `0013` → `0014` in a fresh
socket-only PostgreSQL cluster. It verifies that existing synthetic accounts,
Roo roles, moderators and installations are unchanged, the migration grants no
implicit appointments, and the database rejects a second owner or invalid role.
The runner blocks `.env` loading and external network access, restricts database
connections to that cluster, and removes all temporary data afterward. Its
default suite covers Chat governance, permissions, account bans and privacy;
additional Django test labels can be supplied for related regressions.

The 2026-10-05 PostgreSQL regression run passed all 121 tests across governance,
permissions, account bans/privacy, account sessions, session/device binding,
device authentication, bootstrap APIs, throttles and deletion tasks, including
the row-locking concurrency cases. Django system checks passed and migration
drift reported no changes. Governance and permission modules are included in
the main CI test list. Production appointments remain unchanged.

Migration `community_chat.0010_moderator` was created with explicit approval and
applied to disposable SQLite test databases on 2026-09-09. The permission,
account session, device authentication, bootstrap API and throttle suites ran
67 tests: 64 passed and three existing row-locking tests were skipped on SQLite.
The schema drift check reported no pending changes. Tests used isolated settings
with environment-file loading and external networking disabled.

Apply this reviewed migration in production before enabling the role service.
Its scope is only the new Moderator table; it changes no existing admin records.
Production migration/application and deployment still require explicit approval
under AGENTS.md. No production migration or rollout was performed.

## Channel message deletion

`GET permissions/` also returns `can_delete_channel_messages`. A verified
installation on an active account needs either a Chat owner or admin appointment
or a current MLAI admin or committee appointment. This flag grants no authority
to edit messages, manage users or resolve reports.

The client first calls [the message deletion API](mlai-chat-bridge-contract.md#deleting-a-channel-post-or-reply).
For a signed deletion of another member's message the relay checks channel
access and calls `GET relay-roles/<public_key>/?include=message_delete` with
`channel_id` (canonical UUID), `buzz_event_id` (64 lowercase hex characters)
and `origin` (`native` or `slack`) from the stored event. This read-only
response echoes the three fields and adds `can_delete_channel_message` to
the ordinary role response. A malformed target returns 400. The relay must
reject a mismatch, a false grant or a lookup failure. Each lookup rechecks
the verified account and current appointment. A mirrored message requires a
successful Slack receipt for that account and that exact link.

## Native boost charges (relay only)

The relay can charge a native top-level post in #boost-my-startup before it
stores it, the same way Roo charges a Slack post: 8 Roo, or 4 with a ready
monthly update, with no admin or owner exemption. Both endpoints live under
`/api/v1/points/` and need `Bearer COMMUNITY_CHAT_BOOST_SERVICE_TOKEN`, a
debit-capable secret of at least 32 bytes that must differ from
`COMMUNITY_CHAT_ROLE_SERVICE_TOKEN`. Post to the exact paths, with the
trailing slash; a POST without it is not redirected.

- `POST boost-posts/native-admissions/`: body `{"event_id", "public_key",
  "channel_id", "relay_url", "dry_run"}`. `channel_id` must equal
  `COMMUNITY_CHAT_BOOST_CHANNEL_ID`. Answers: 201 `approved` (200 on a replay
  of the same event, which is charged once), 402
  `insufficient_points` with the Slack message text, 404 `member_unlinked`, 409
  `refunded`, `voided` or `idempotency_conflict`, 400 `invalid_post`.
  `dry_run: true` writes nothing. Every answer echoes `event_id` and
  `relay_url` and is `Cache-Control: no-store`.
- `POST boost-posts/native-admissions/refund/`: body `{"event_id",
  "public_key", "reason"}` with reason `store_failed` or `charge_uncertain`.
  Answers 200 `refunded`, `already_refunded` or `no_charge`. It locks the
  member before looking for the charge. With no charge it leaves a 24-hour
  tombstone, so a charge still in flight is answered `voided`.

The charge is a `TOOLS` ledger row keyed `boost_post:native:<community>:<event>`
with reference `native:<event>`. When the bridge mirrors a charged native post
to Slack under the member's own token, Roo's Slack admission is approved
against that charge with `native_origin: true` and no second debit. It does
this only when such an unrefunded charge exists; otherwise the Slack charge is
unchanged. While a charged post's Slack link is not written yet, the Slack
admission answers 503 `native_mirror_pending` with `retry_after_seconds` (15)
and `retry_window_seconds` (87300) and stores nothing. This covers up to
24 hours of active delivery and up to 15 minutes after it completes or dies.
Roo sends `retrying_native_mirror: true` once it has observed this response.
The backend keeps checking the original delivery candidates for that Slack
root as they age out. An unresolved live debit can then be reconciled after Roo
exhausts its bounded retry window. Pending answers leave the ordinary Slack
retry budget available for other errors.

The admission and refund endpoints compare `relay_url` by host only, so a
trailing slash or path in the relay's `MLAI_CHAT_BOOST_RELAY_URL` is accepted.
The backend prices exactly one room (`COMMUNITY_CHAT_BOOST_CHANNEL_ID`), and the
relay refuses to start with more than one `MLAI_CHAT_BOOST_CHANNEL_IDS` entry.

## Account-wide bans (locally validated, 2026-09-22)

The approved `core.0069_account_ban` creates a retained `AccountBan` record with
a protected account reference and unique canonical email. See the exact
[schema scope](../plans/account-ban-schema-2026-09-22.md) and
[migration](../core/migrations/0069_account_ban.py). With explicit user approval,
the migration was created and applied only to disposable local PostgreSQL
databases. Replay from `0068` preserved an existing synthetic account unchanged
and verified the case-insensitive email uniqueness constraint.

A ban sets `User.is_active=false`, increments `auth_version`, revokes Chat
access/refresh/bootstrap credentials and pending password reset challenges, and
pauses Slack imports. Django session hashes also include the authentication
version, so lifting a ban cannot revive old browser sessions. Magic-link
verification explicitly rejects banned accounts. The user save boundary
prevents stale profile/Slack updates from reactivating the account, replacing its
email or reducing the authentication version.

The existing device-revocation service cancels bound invitations, removes relay
memberships and fences private mirror registrations for every owned device.
Historical keys reassigned to another account are protected. The bridge worker's
maintenance turn retries pending revocations; failures preserve the ban and are
reported as pending rather than falsely confirming full revocation. Both ban and
unban actions use Django's administrator audit log. Django Admin also exposes
these service-backed actions; retained ban records cannot be deleted there.

Eight database-backed account-ban tests passed, covering every-device revocation,
retry after an adapter outage, preserved email, blocked case-variant signup,
magic-link denial, stale JWT/Chat credentials after ban and unban, the admin API,
member/moderator denial, and the database email constraint. Database-free
regressions also cover directory and ban guards.

The related PostgreSQL regression run passed all 112 tests across account bans,
Chat permissions/sessions, Slack mentions, authentication contracts, JWT sessions
and password APIs. Django system checks and migration drift checks passed. The
new ban and directory regression modules are included in the main CI test list.

`scripts/test_account_bans_disposable.py` replays the migration and runs these
tests using a fresh socket-only PostgreSQL cluster, synthetic settings, no `.env`
loading and no external network access. The runner also accepts specific related
test-module labels. It removes the cluster and its data after each run.
Production migration and deployment have not been performed.

## Channel audience mentions

Members and moderators may use `@channel` and `@here` by default, matching
[Slack's default messaging permissions](https://slack.com/help/articles/115004855143-Manage-who-can-notify-a-channel-or-workspace).
`@everyone` is limited to general for non-admins; guests cannot use it. Channels
with 10,000 or more members restrict `@channel` and `@here` to administrators.
MLAI Chat admins may use all three in any channel they can access. This does not
add members to a private channel or grant access to it.

The relay checks the signed sender's effective role. The public bridge rechecks
the active device/account role before posting, reads Slack's `is_general` and
member count, and emits Slack's required `<!channel>`, `<!here>` or `<!everyone>`
syntax. Admin `@everyone` outside general maps to `<!channel>` so only that
channel's audience is notified. Code, escaped text and links remain literal;
thread replies and edits do not create audience notifications. Mirrored private
channels use the same conversion through the connected owner's Slack user token,
so Slack also applies that account's current workspace restrictions. Direct and
group messages stay silent.

This implements Slack's default permissions, not synchronization of custom
workspace or Enterprise policy: the current bot integration does not expose
those settings. No migration or role-promotion sync is required.
