# MLAI Chat bridge contract

Server account unread and Slack read sync are implemented behind default-off
flags. Follow [the coordinated inbox rollout](mlai-chat-inbox-rollout.md) for
capability prerequisites, controlled acceptance, rollback and retained legacy
client paths. Implementation approval does not establish deployed state.

The membership adapter's `inbox_erasure_v1` capability supports private
`DELETE /v2/inbox-accounts/{account_key}` after access revocation. Successful
responses echo `community_id`, `account_key`, status `erased`, integer
`deleted_rows` and zero `remaining_rows`. Retries are idempotent. Active
bindings/membership return a conflict. This proof covers relay read cursors,
cursor exports and account revisions only; the existing bridge-copy deletion
target must also clear its own retained cursor payloads and journals.

The community bridge provides a live, bidirectional view of selected public
Slack channels inside MLAI Chat. Slack remains usable throughout the rollout;
MLAI Chat is another client surface, not a one-time data migration.

## MVP scope

### Voice messages in linked public Slack channels

Slack-origin audio shares use the existing authenticated attachment preview and
streaming path. MLAI Chat-origin voice messages can share one Slack-hosted WAV in
the mapped channel or thread. Add that Slack channel ID to
`SLACK_VOICE_UPLOAD_CHANNELS` after the adapter supports `POST /v1/voice-media`
and the channel's existing posting actor has Slack `files:write`. The setting
is empty by default. A member's existing grant needs the scope from a new
authorization where it is missing. Keep the room's existing bridge identity and
membership policy.

### Images from MLAI Chat in linked Slack channels

Slack cannot read `chat.mlai.au/media/` (reads need member Blossom auth), so an
MLAI Chat image used to reach Slack as raw `![image](url)` text. The backend now
posts the message with Slack blocks: the words as section blocks, then one
image block per signed JPEG, PNG or GIF (up to 10, 20 MiB each). Each image
block's URL is a signed backend link,
`/api/v1/integrations/bridge/slack-image/<token>`, which streams the bytes from
the adapter's `POST /v1/image-media` after it re-checks the signed event, its
`imeta`, and the current public channel mapping. No Slack upload or extra scope
is needed, so member and bot posts behave the same. (A first version uploaded
files to Slack; member Slack grants have no `files:write`, so it always fell
back.) WebP and any image that cannot be shown this way stay links. Edits keep
the original image blocks.

### Voice notes from MLAI Chat in linked Slack channels

A Chat voice note used to reach Slack as `[Voice message](chat.mlai.au/media/...)`,
which Slack members cannot open. Now, in every linked channel (unless
`SLACK_VOICE_UPLOAD_CHANNELS` lists channels or is `off`), the backend uploads
the WAV as a native Slack file when the poster can: the bridge bot, or a member
whose Slack grant has `files:write`. Otherwise, or when Slack refuses the upload
with `missing_scope`, `not_allowed_token_type`, `no_permission` or
`restricted_action`, the voice line becomes a signed backend link,
`/api/v1/integrations/bridge/slack-voice/<token>` ("Play voice message"), which
streams the WAV from the adapter's `POST /v1/voice-media` after the same checks
as images, with byte ranges for Safari. Other Slack errors still retry.

Deploy the Chat adapter before the backend. Keep the backend workflow variable
`SLACK_VOICE_UPLOAD_CHANNELS` empty for the first deployment. After the linked
staging channel passes [voice acceptance](mlai-chat-bridge-staging.md#bidirectional-message-matrix),
set the variable to the approved public Slack channel IDs for the canary.
Clearing it stops new hosted voice uploads. Use the existing reconciliation
path for any share already in flight.

The adapter matches the signed create event, author, current channel
registration and attachment hash before returning the WAV to the backend.
The worker stores the Slack upload's file ID in its frozen command before
sharing. A lost share response reconciles by the exact file ID in the
destination, with the same author and thread. A second upload is never used to
resolve an uncertain share. This upload path applies to linked public channels.

Use [the staging matrix](mlai-chat-bridge-staging.md) before enabling a channel.

- Operators explicitly map a public Slack channel to one MLAI Chat channel.
- New messages, replies, edits, deletes, the full emoji-mart Unicode 15 reaction catalog
  (including Slack aliases, flags, ZWJ sequences and skin tones), and safe Slack shortcode reactions are mirrored after
  the matching adapter parity release and after
  the mapping is enabled. Shortcodes use canonical `:name:` content with an
  inner `[a-z0-9][a-z0-9_+-]{0,61}` name so the full value stays within MLAI
  Chat's 64-scalar reaction limit; longer Slack custom-emoji names fail closed.
  General historical backfill is out of scope for mapped public channels. A
  bounded, operator-confirmed repair command exists only for pre-cutover messages
  whose retained Slack receipts still contain resolvable user/channel references.
- For a mapped public MLAI Chat channel, Slack can delete a mirrored post by
  workspace, channel and the original message timestamp. The bridge handles
  deletion events with no original author payload. A later edit revision
  cannot override the deletion or update a deleted mirror.
- When Roo confirms a rejected Boost My Startup root is gone from Slack, it
  also queues the deletion directly using the recorded admission. The bridge
  can remove the mirror without a Slack callback. Retries use the same receipt.
- Direct messages, private channels, huddles, workflow payloads, ephemeral
  messages, and Slack Connect channels fail closed unless separately approved.
- Attachments remain represented as safe provider-hosted links in the durable
  bridge event. For Slack image links, the authenticated MLAI Chat preview API
  may fetch the image on demand and return a bounded, private-cache response.
  Public-channel images use the bridge bot and must be shared in an enabled
  Slack channel mapped to MLAI Chat. Private-DM images use the requesting
  owner's current Slack grant and must belong to that owner's live or paused
  private mirror. The proxy never exposes either Slack token or stores image
  bytes in bridge records/the database; unsupported or out-of-scope files fail
  closed.
- Mirrored messages are visibly attributed to the source author and platform,
  but are signed/sent by a dedicated MLAI bridge identity.
  For MLAI Chat messages delivered to Slack, the `MLAI Chat` attribution is a
  hyperlink to the original message in the browser app at
  `COMMUNITY_CHAT_FRONTEND_URL/channels/<channel>?messageId=<event>`. Creates,
  replies, and subsequent edits use the same message target. Existing Slack
  posts gain the link when edited; there is no historical rewrite.
- Chat-origin writes into public Slack require current account AI-sharing
  permission, since that public history can be used as Roo context. Creates,
  edits and reaction additions recheck consent at dispatch, including retries;
  deletion and reaction removal remain possible after withdrawal. Missing
  disclosure or a legacy key-only identity blocks the outbound delivery under
  the normal retry/dead-letter policy. Local Chat delivery is unaffected. See
  [account privacy controls](community-chat-account-privacy.md) for remaining
  downstream context and native-agent gates.

### Video, documents and other files from MLAI Chat in linked Slack channels

Every other signed attachment on a Chat message (video, PDF and other
documents, WebP, audio files; up to 10, 100 MiB each) follows the voice rules.
A message with exactly one such file, and no voice note, uploads it as a
native Slack file under its Chat file name when the poster can upload, in the
same channels `SLACK_VOICE_UPLOAD_CHANNELS` allows. Otherwise, or on the same
permanent Slack refusals, each file's Chat link becomes a signed backend link,
`/api/v1/integrations/bridge/slack-file/<token>`, which reads the file from the
adapter's `POST /v1/file-media` after the same checks as voice and images.
Video, audio and raster images open inline (with byte ranges); every other
type downloads, under a sandboxing CSP. Files over 25 MiB get no link (the
backend reads the whole file on each open) and are named with "open it in
MLAI Chat". Edits keep the signed links. The adapter must ship `/v1/file-media`
before this backend change.

In Slack DMs and private channels mirrored through `slack_dm_mirror`, a voice
note, JPEG/PNG/GIF image or other file from an owner device becomes the same
kind of signed link (voice, image or file). The create records the signed media
as `chat_media` on the delivery, so edits keep the links. The adapter exports a
private room's file only when its author is one of the owner devices in that
room's registration. Native uploads are not used there yet.

## Public Roo mentions from Chat

Slack can attribute a mirrored Chat post to its verified member poster or to
the bridge bot fallback. The visible author header is presentation and must
never grant a transport identity the human's permissions. Public Roo resolves
API-posted `app_mention` events through
`GET /api/v1/integrations/bridge/roo/actor`, authenticated exclusively with
`ROO_API_KEY` (not the general internal key).

Query parameters are `workspace_id`, `channel_id`, `message_id`, `thread_ts`,
and `bridge_user_id`, taken from the verified Slack event. The backend finds the exact completed
Chat-to-Slack message link in that workspace and enabled public channel,
checks the reply thread and deletion state, and resolves the original signing
device through the current account identity link. For member posts, the sender
must match the server-recorded poster of that exact acknowledged create
delivery, including its canonical owner, grant, connection and consent epoch.
The command hash, verified provider receipt, destination timestamp, channel and
thread must agree. Current account device, Slack attribution link, grant consent,
posting scope and joined channel membership are revalidated without token
refresh or provider calls. For bot fallback the sender must match
`SLACK_BRIDGE_BOT_USER_ID`; modern account-bound bot records also require their
exact delivery acknowledgement. Legacy configured-bot links remain supported.
Legacy key-only identities,
revoked devices/accounts, missing AI-sharing consent, and messages without an
explicit signed Roo mention cannot delegate an actor. Private mirrors are
outside this endpoint's scope.

The version 2 response echoes that scope and returns `version: 2`,
`posting_mode` (`member` or `bot`), canonical `actor_profile_id`, legacy human
Slack `user_id`, `source_event_id`, `recipient_targets`, and the stored source
`text` with signed Slack mention IDs rendered for Slack. A resolved human
`user_id` may equal the observed transport sender only for verified member
posting. The actor currently requires a linked Slack identity; recipients do
not. Roo uses
that human actor in its existing permission checks; this does not grant points
administration or change role policy. Caller-supplied names, text and actor IDs
are ignored. Successful responses are `Cache-Control: no-store`.

Explicit native recipient selections use signed tags
`["mlai-mention", "<64 lowercase hex device key>", "<display label>"]`.
The authenticated callback replaces any normalized recipient hints with these
raw source tags. At most 20 are accepted; labels contain 1–80 characters and
exclude controls, backticks, angle brackets and `@`. A corresponding `@label`
must occur in source prose outside Markdown code. Generic `p` tags, broadcasts,
reply participants, routing tags and plain names never select award recipients.
Ambiguous identical labels for different accounts are omitted. At actor resolution,
each key must still belong to an active, verified, non-revoked community device;
multiple keys for one account collapse to one target:

```json
{"kind":"mlai_profile","profile_id":"<public profile UUID>","display_name":"<current account name>","source_labels":["<signed label>"]}
```

`source_labels` preserves the matched signed selection labels, even if the
account was renamed later. Roo excludes these exact mention spans from amount
parsing; a name containing `4 points` cannot supply the award amount.
Labels confer no identity or authority. Roo must escape display names in
provider replies and restrict a native award to this verified target set. An
empty target set requires an explicit selection, never fuzzy name resolution.
Existing messages without these tags cannot retroactively authorize a target.

For a new message in a public Community mirror, the bridge converts a signed
selection of the configured Roo Points worker key with the label `Roo` to the
configured Public Roo Slack mention. The worker's key does not name a recipient
and does not confer native agent authority. The directory exposes that same
public key as `mention_alias_pubkey` on the official Roo Slack row so clients
can offer a single choice. The `#roo-points` picker keeps the native worker
available for its existing native points-request syntax. This applies to new deliveries only and leaves
other names, keys, Slack workspaces and private rooms subject to their existing
routing rules.

At authenticated ingress the server replaces any supplied
`mlai_mention_bindings` metadata with bounded key/profile bindings from the
device enrollment valid at signed `raw_payload.created_at`. Enrollment and
source timestamps may fall within the same second; conflicting canonical owners
within that second are omitted. Historical revoked enrollments identify the
original owner only and never grant current access. Resolution requires the
current verified device owner to match that original profile. A revoked key
later enrolled by another account cannot redirect a pending or retried award.
Missing source timestamps or bindings confer no native recipient authority.
The native introduction receipt path applies the same source-second ownership
check locally before persisting its canonical author, and rechecks it under that
account's lock. Delayed introductions cannot reward a later owner of a reused
key. Unknown or ambiguous original authors are ignored as unavailable members.
The actor response's top-level `source_labels` retains every validated signed
prose label, including ambiguous or currently ineligible recipients, solely to
exclude those label spans from amount parsing. A target may include its valid
canonical `slack_user_id` so Roo can recognize the same person when both native
and Slack mention tags were selected.

An absent delivery link returns `409 bridge_delivery_pending`: Slack can send
its callback before the posting worker commits the link. Roo briefly retries
the read, then leaves its durable event receipt retryable. Unknown senders
return 404; invalid/revoked delegation returns 400/403. An authentication error
or unavailable endpoint must also remain retryable, never fall back to the
bridge bot's identity.

Roll out this backend endpoint before the corresponding Public Roo change.
Both use the existing Roo API key and bridge configuration; no schema or Slack
scope changes are required. Do not replay an old points request automatically.

## Public Roo observations and meme images

The Roo-only actor endpoint also accepts `purpose=community_post` for
originals in active public Community mirrors. It requires a current account,
device, consent and an acknowledged account-bound create from either posting
mode. The response echoes the exact transport scope and returns
`source_event_id`, `posting_mode`, `actor_profile_id`, a verified
`actor_slack_user_id` or empty string, original `text`, `mentions_roo`,
`has_media` and `images`. A message with a signed tag still needs the
ordinary mention resolver before it can run a command. The observation
does not provide recipient authority.

Only untagged top-level images in MLAI's public `#random-and-memes` can
supply image descriptors. Each descriptor contains `sha256`, `mime` and
`size`. The limit is three signed JPEG, PNG, GIF or WebP images totalling
8 MiB. The caption excludes those attachments. Add `image_sha256` to the
same authenticated query to read one descriptor's bytes. The backend repeats
the checks and uses the event-scoped adapter export. Caller URLs never
select media. A size or digest mismatch fails closed. Responses are no-store.

The [automatic reward contract](roo-chat-only-points.md#community-post-rewards)
covers canonical recipients. Deploy this backend before Public Roo. No new
configuration, database changes or historical replay are needed. The
[offline post tests](../integrations/tests_bridge_community_post.py) use
synthetic receipts and a stub adapter.

## Automatic link-love replies

The Roo actor endpoint also accepts `purpose=link_love` for original replies in
`ROO_LINK_LOVE_SLACK_CHANNEL_ID` (default `C09BQAWJ66R`). This reward-only path
requires the exact completed delivery acknowledgement, enabled public mapping,
current verified Chat account/device, consent and original posting authority.
It returns a canonical account profile, stored reply text, optional Slack alias
and whether the author owns the root. It requires neither a Roo mention nor a
Slack account and never grants general command or administrator authority.

`POST /api/v1/points/system/award/` can select `target_profile_id` instead of
`target_slack_id` for link-love with the strict Roo credential, a verified
consenting account, exactly two points, reason `link-love` and a stable
link-love operation key. The backend canonicalizes Slack and Chat keys to one member/post operation,
honoring historical Slack awards. It returns the account display name for
escaped presentation, independently of recipient identity. No schema changes.

Deploy the backend before Roo. Deployments do not replay historical replies.

## Canonical event

Every verified provider event is normalized to:

- receipt key and source platform;
- source channel, message, optional parent, and author identifiers;
- one delivery operation: `create`, `edit`, `delete`, `reaction_add`, or
  `reaction_remove`;
- sanitized text, deferred Slack user/channel reference metadata, and HTTP(S)
  attachment links; and
- non-secret adapter metadata.

Slack creates also retain the source timestamp and whether Slack explicitly
broadcast the reply into the channel. The adapter signs that timestamp into
provenance while keeping the relay event's durable outbox timestamp unchanged,
so historical repairs remain idempotent and clients can restore Slack ordering.

Provider-specific payloads stay at the ingestion edge and are cleared under the
raw-payload retention policy. The only provider markup copied into canonical
metadata is the Slack message text needed for deferred user/channel resolution;
it is never sent to a destination without sanitization. Delete events
deliberately retain no message content.

## Recent-first Slack timeline imports

`MESSAGE_SYNC_RECENT_HISTORY_ENABLED=false` is the compatibility default. With
this switch and `MESSAGE_SYNC_ENABLED=true`, background discovery provisions
eligible owner conversations through the existing Slack membership, device,
consent, OAuth and history-window checks. Each conversation's archive lane first
imports up to 50 admitted timeline messages, newest first, then saves its cursor
and becomes idle. Existing public bridge mappings use the same 50-message first
pass, within their existing 30-day source window. Restricted Slack apps still
fetch at most 15 per provider call (15 + 15 + 15 + 5); verified internal and
Marketplace distributions can fetch the 50 in one call. Shared quotas, fairness,
leases and Retry-After remain in force. Closed/nonmember source-only private
conversations are not pre-provisioned. Existing imported content is preserved.

A shallow preload is availability, never full-archive coverage. Private rooms
become readable through their existing acknowledged-delivery or verified
provisional-room paths. A paused archive no longer keeps the initial-import
status spinning once its deliveries finish. Head repair covers the imported
range and subsequent arrivals; it cannot quietly start an unseen deep archive.
Known thread roots retain their independent reply-repair lane. The count limits
the conversation timeline, not the sum of all replies in those threads.

Status responses advertise `recent_history_enabled`. Compatible desktop, browser
and mobile clients request older history only after scrolling past the imported
relay window, using the existing authenticated control endpoint:

```json
{"action":"page_history","channel_id":"<MLAI room UUID>","request_key":"<64-hex boundary event ID>"}
```

`PATCH /api/v1/community-chat/slack/` returns content-free `has_more`, `pending`
and `retry_after_seconds` fields. The opaque request key only coalesces demand;
it cannot choose a Slack cursor, widen consent or authorize content. Repeated
polls and concurrent devices share a batch. A different boundary can request
another 50 after the current target is reached. The client waits for delivery,
revalidates its terminal relay page and extends the existing cursor chain while
preserving visible messages. Errors, navigation, backgrounding and account or
inventory changes cannot certify source exhaustion or project a stale response.
`has_more=false` describes the exhausted accessible scan, including Slack source
limits; it is not proof of complete Slack retention or message deletion.

Private demand requires current owner consent, grant authority, a verified
account device and exact room membership. Shared public bridge demand requires an
active community account and verified device; it only schedules an existing,
enabled admin-approved bridge. It returns no names or bodies and grants no relay
read access. This lets community members read shared public scrollback without
linking personal Slack. A mapping change or paused/revoked sync state rejects the
old request. Polling uses the existing device/account snapshot throttle rather
than consuming read-receipt or connection-management budgets.

Release the compatible web, desktop and mobile clients before enabling the
switch, and retain the switch off until the supported-client rollout permits
older-history requests. The switch is wired through workflow, deployment,
remote environment validation and application settings. No production switch is
changed by this implementation. Disabling it resumes existing full-archive
behavior from saved cursors; seed turns wake paused archives without overriding
provider backoff or live leases. No schema migration is required.

## Delivery guarantees

`GET /api/v1/community-chat/slack/delivery/?channel_id=<uuid>&buzz_event_id=<64 lowercase hex>`
checks one public Chat post or thread reply. Use the account session for the
verified key that signed the message. The response is private and uncached.
This read has an independent account limit of 240 requests per minute by
default (`COMMUNITY_CHAT_SLACK_DELIVERY_RATE`). It never contacts Slack, queues
a retry or returns message text or provider errors.

| Status | Meaning |
| --- | --- |
| `pending` | Queued, waiting for a parent, processing or retryable. Poll with backoff. |
| `delivered` | A completed create, live message link and verified provider acknowledgement agree. `slack_url` opens the exact Slack timestamp. |
| `rejected` | A terminal failure without evidence of a possibly accepted write. The bounded `reason` is `device`, `ai_sharing`, `slack_connection` or `other`. |
| `unknown` | No conclusive result. This includes requests arriving before ingestion, uncertain acknowledgements, removed copies, private rooms, other senders and stale mappings. |

Treat timeouts, throttling, unknown results and stale device snapshots as
unconfirmed. Do not resend automatically. Device verification and AI consent
changes apply to future sends and eligible retries. They do not replay a
rejected post. Existing operator recovery requires a separate investigation.

Slack progress and read snapshots use a separate polling budget: 120 requests
per minute per authenticated device, plus a 600-per-minute account ceiling.
Legacy account sessions without a verified device binding share the device
budget within their account. Mark-read acknowledgements have an independent
60-per-minute account budget, so background polling cannot block a user's read
action. These API budgets do not change Slack provider admission or fairness.

Per-conversation refresh status counts only deliveries for the current audience.
Cancelled deliveries retained as tombstones after an old room was replaced do
not keep its replacement in an error state. Current-room failures remain visible;
this status check neither replays cancelled deliveries nor changes source reads.

- `(source platform, receipt key)` is the ingestion idempotency boundary.
- Public Slack-to-Buzz creates also deduplicate by mapped destination and Slack
  channel/message identity. Live callbacks and history scans hold the same
  mapping lock before checking existing creates, deletion tombstones and message
  links. A different callback receipt cannot create another copy or replace a
  failed delivery's frozen request. A later explicit thread broadcast retains
  its separate channel representation once; repeat scans do not recreate it.
  Edits, reactions and explicit operator repair queues keep their own paths.
  This prevents new duplicates; existing delivered duplicates require reviewed
  reconciliation that preserves replies and reactions, not deletion by text.
- A durable outbox is claimed transactionally and retried with bounded backoff.
- Receipt creation, outbox creation and receipt status commit in one transaction.
  A crash before enqueue rolls back the receipt so Slack can retry.
- Public Buzz deliveries checkpoint their complete adapter request in the
  reserved `_buzz_envelope_v1` outbox payload field before the first network
  send. Retries reuse that request, including attribution and timestamp, even
  after an uncertain acknowledgement or an author profile change. This uses
  the existing public outbox schema; private message storage remains encrypted.
- Public and private delivery loops run independently. A slow private batch
  cannot delay public delivery. This lane separation does not yet provide the
  durable per-conversation fairness scheduler described in the reliability plan.
- Message links map source IDs to destination IDs so replies, edits, and deletes
  address the correct provider object.
- Slack sends use a deterministic `client_msg_id` derived from the durable
  delivery row. Reaction objects use a stable hash of the immutable source
  message, reaction name, and source author so removal targets the exact mapped
  reaction rather than the parent message.
- Delivery is at least once; adapters must be idempotent for a claimed outbox
  row. Ordering is best effort within one mapped channel.
- Replies whose parent mapping is not ready are parked without consuming the
  provider retry budget. Completing the parent wakes its parked children
  immediately. Parking rechecks the parent mapping under the child's row lock;
  completion locks matching processing or waiting children before waking only
  waiting rows, so a concurrent park cannot miss the wake or lose an active claim.
  Timed recovery checks back off through 10, 30, 120, 300 and 900
  seconds, then remain capped at 900 seconds; the schedule and attempt count
  survive worker restarts in the existing outbox. With durable message sync
  enabled, long-running archive imports retain unresolved children. The legacy
  worker still applies its bounded age and dependency-attempt limit. Neither
  mode automatically flattens an unresolved child. The default-off dependency
  verdict policy below can resolve terminal waits; separately approved operator
  cleanup may flatten eligible unfrozen Slack-to-Buzz replies.
- Exhausted deliveries enter a dead state for operator inspection and replay.
- Immutable unsupported operations, such as a reaction outside the supported
  Slack bridge set of the deployed adapter version, enter the dead state immediately instead of retrying
  forever under durable sync. Transient provider failures retain their existing
  retry policy. Both public and private adapters validate the exact signed
  reaction string against the bundled emoji-mart Unicode set, the legacy seven,
  and canonical Slack shortcodes; padded content fails closed.
- Public Buzz edits/deletes whose create has not yet been mapped use the
  dependency queue. Completing the create wakes both replies and mutations.

The backend reaches the Rust sidecar with `BUZZ_BRIDGE_ADAPTER_TOKEN`. When the
backend and MLAI Chat share a private network, it uses the adapter's private
`POST /v1/deliveries` endpoint on port 8090. The authenticated
`POST /v1/lookups` endpoint is restricted to the same mapped-channel allowlist
and is used only to reconcile trusted events signed by the bridge key. The
production cross-VPC deployment
uses the exact TLS base `https://chat.mlai.au/_mlai/bridge`; Caddy strips that
prefix and proxies to the same private adapter, which is not bound to a public
port. No other public adapter host or path is accepted. The sidecar posts relay
events to
`/api/v1/integrations/bridge/buzz/events`; it signs the exact raw body and Unix
timestamp with `BUZZ_BRIDGE_CALLBACK_SECRET`. The API rejects bodies over 256
KiB, invalid signatures, and callbacks outside the five-minute replay window
before parsing the JSON.

## Loop prevention

- Slack events authored by the configured bridge bot are ignored.
- MLAI Chat events authored by the dedicated bridge public key are ignored.
- Adapters attach source/message provenance where the provider supports it.
- A mirrored event is never forwarded to a third platform during MVP.

## Identity and privacy

Account-to-Slack and account-to-MLAI-key bindings are separate, verified
records. The bridge never impersonates a human or holds a human chat private
key. Logs contain provider IDs and outcomes, not message bodies, invite codes,
tokens, or private keys.

## Slack application setup

Use a dedicated Slack app and bridge bot, installed only into the explicitly
mapped public channels. Configure the Events API request URL as
`https://api.mlai.au/api/v1/integrations/bridge/slack/events`, subscribe to the
bot events `message.channels`, `reaction_added`, and `reaction_removed`, and
grant only `channels:history`, `channels:read`, `chat:write`, `files:read`,
`reactions:read`, `reactions:write`, and `users:read`. Record the bot user ID as
`SLACK_BRIDGE_BOT_USER_ID` so its messages and reactions are discarded for loop
prevention.

### Permanent member source

Community and Members content history and intake require a current authorized
member reader. There is no bot/both source selector. A complete zero-reader
assessment records `sync_paused_reason=no_reader`, preserves durable checkpoints
and retries after 60 seconds. Unknown membership also holds work. Bot callbacks
receive a separate retired-source receipt and cannot reserve the member content
key. Pending member callbacks keep their encrypted payload until authority
recovers. Scrolling reports retryable `slack_history_unavailable` while no reader
is available; it cannot create bot authority. Reconnecting or joining resumes the
normal worker, with a fresh cursor when the reader's authority changes.

Member posting, member-channel discovery and private event routing are permanent
paths. The four former rollout settings are removed from settings and deployment:
`SLACK_MEMBER_CHANNELS_ENABLED`, `SLACK_COMMUNITY_SEND_AS_MEMBER`,
`SLACK_COMMUNITY_SOURCE` and `MESSAGE_SYNC_EVENT_ROUTING`. A stale value cannot
select the former implementation. The shared `MESSAGE_SYNC_ENABLED` processing
pause, owner-inventory prerequisite and optional channel restriction remain.
Reductions and revocations continue while expansion is paused.

The bot may still post for an approved unlinked account. Mutations retain the
original posting actor; deleting a reader strategy never relabels an existing
command or receipt. Historical comparison markers remain decodable for retained
queues and privacy erasure, but there is no live comparison writer or finalizer.
Status reports current reader availability, without inventing an elapsed window.

The owner requested expedited cleanup on 23 October 2026, superseding the former
seven-day comparison and fourteen-day observation rollout gates. Those windows
and the waived iOS/human checks are not recorded as passed. See
[permanent operations](slack-member-permanent-operations.md) for release and
recovery behavior. Dated phase documents describe the retired rollout.

### Member-managed rooms

The former bot lifecycle and fixed deployment mapping lanes are retired. Current
member grants, verified public membership, Mirror/Hold/Exclude decisions and
managed relay audiences control discovery and delivery. Metadata by itself never
grants membership or a synchronized audience.

Every adapter room request explicitly states `audience: community|members`.
Community rooms retain their existing identities and access policy; Members
rooms require the Phase 2 private-stream and bridge-managed membership contract.
A registered room's audience, bridge ownership, Slack identity and room UUID
are immutable. Adapter synchronization cannot widen an existing Members room
into a Community room. Slack archive/deletion, private conversion and Slack
Connect observations stop the delivery gate. Slack Connect channels remain
unsupported.

The refresh queue coalesces events by channel. Claims lease due rows without
reading Slack. Completion, retry and exhausted-attempt cleanup compare the
claimed row version, preserving a newer event queued during processing.
Adapter failures also compare the captured policy and metadata, so an older
name conflict cannot replace a newer administrator exclusion or rename.
Operator room descriptions/topics remain unmanaged until Slack changes the
adopted baseline; bridge-discovered rooms follow Slack metadata.

A Slack channel ID change can rekey an **unmapped** row and its history source.
For a mapped row, the helper preserves the original source ID, destination UUID
and adapter identity, records `rekey_requires_room_migration`, and queues that
original identity for review. It does not retarget the registered room or
fabricate an older Slack identity. The ID-change router must not be enabled
until an explicit room migration/archive-and-recreate contract is implemented.

Migration 0050 adds audience and member-authority state, removes the obsolete
workspace lifecycle cursor and bot-membership flag, and removes only the exact
unmapped private manifest rows seeded by 0049. Its rollout still requires the
owner's exact production migration-plan approval; source/test approval does
not authorize applying it in production.

The public-channel normalizer continues to ignore direct messages, private
channels, and payloads marked as shared/external. A separate consent-gated DM
path handles Slack IMs and multi-person IMs for one linking owner. The owner's
verified MLAI Chat key and deterministic shadow keys for the other participants
determine a private destination conversation. Other participants do not need to
link and do not gain access to that owner-controlled copy; if they link, they
receive independent mirrors. Slack Connect conversations remain excluded.
Private message bodies use a dedicated encrypted queue and are erased after
delivery; they never enter public bridge receipts, Roo, organization memory,
search, or analytics. Operators must also confirm that every public mapped
channel is not a Slack Connect channel before enabling it. Rotate the Slack
signing secret, adapter token, callback secret, and bridge Nostr key
independently.

The bridge Nostr public key is intentionally non-secret. Configure that same
lowercase 64-character value as `MLAI_BRIDGE_PUBKEY` in browser, desktop, and
mobile release jobs. Clients trust provenance tags only when the Nostr event is
signed by this key. Never expose the corresponding private key or any Slack
credential to a member client.

## Required backend settings

```dotenv
SLACK_BRIDGE_BOT_TOKEN=xoxb-...
SLACK_BRIDGE_SIGNING_SECRET=...
SLACK_BRIDGE_BOT_USER_ID=U...
BUZZ_BRIDGE_ADAPTER_URL=https://chat.mlai.au/_mlai/bridge
BUZZ_BRIDGE_ADAPTER_TOKEN=...
BUZZ_BRIDGE_CALLBACK_SECRET=...
SLACK_OAUTH_USER_SCOPES=channels:history,channels:read,groups:history,groups:read,im:history,im:read,im:write,mpim:history,mpim:read,mpim:write,chat:write,team:read,users:read,reactions:read,reactions:write,files:read,files:write
SLACK_DM_MIRROR_HISTORY_DAYS=30
SLACK_DM_MIRROR_DELIVERY_BATCH_SIZE=20
SLACK_DM_MIRROR_SHADOW_SECRET=replace-with-a-long-random-secret
```

For one-click chat linking, add `message.im`, `message.mpim`, `message.groups`, `reaction_added`,
and `reaction_removed` under **Subscribe to events on behalf of users** in the
Slack app and keep the same signed request URL used by the bridge. Reauthorize
existing users to add `mpim:write`, `reactions:read`, `reactions:write`, and
`files:read`, and `files:write` (added 11 Dec 2026 so Chat voice notes upload to
Slack as the member; optional, a grant without it posts a signed play link). The OAuth callback marks DM discovery due after the new user
token is stored.

Each linked member receives an independent, owner-controlled mirror of direct
and multi-person Slack DMs, plus private channels after explicit consent.
The authenticated user token lists internal memberships with
`users.conversations`, using `im,mpim,private_channel` and pages of 20. Existing
7/30-day grants list active conversations. Explicit all-history consent also
lists archived conversations that Slack still allows the owner to read; those
mirrors expose `source_archived: true` and are read-only.
Discovery, paced history and delivery run independently; new mirrors appear
before history completes. Discovery sorts explicit Slack latest-message metadata newest-first and
skips the history request when that marker proves its latest activity is older
than the cutoff, while still creating the conversation in the directory. The channel-metadata `updated` field is not treated as message
activity. Missing or ambiguous activity metadata, and any channel with a staged
live callback, fail open to the bounded history scan. The other participants
are represented by deterministic shadow keys, so linking never gives an
unconsenting participant access to imported history. Participant profiles are
bulk-preloaded with `users.list` and fall back to `users.info` for any IDs Slack
omitted.

Private message queues preserve Slack `<@USER_ID>` entities until delivery.
Single messages, threaded replies, edits and batches resolve names from that
conversation's participant profiles without a new profile lookup or a change
to recipients. Spaces in the rendered `@Full Name` use non-breaking spaces so
mobile treats the name as one mention. Missing profiles retain the source
entity instead of replacing the identity with `@user`; code literals remain
literal. Slack `<tel:number|label>` entities remain intact for client-side
telephone-link rendering.

Normal authorized history refreshes repair previously delivered lossy mentions
from the current Slack source text. Each repair is an idempotent edit of the
existing mirrored message, retains the source revision timestamp, and passes
the existing consent, participant and stale-mutation checks. It does not expand
the history window. Completion records `mention_format_version: 1` only for new queues whose
entities resolved; legacy pending bodies and unresolved IDs remain eligible for
a later source refresh. Queue bodies are still erased on completion. No database migration or operational repair is required.

History requests fetch up to 200 messages, run at the 50-requests/minute
baseline, persist the oldest timestamp boundary, and honor Slack's
`Retry-After` response without blocking OAuth or Community Home. Each persisted
page is released to delivery immediately, so a large scan becomes visible while
older pages continue loading. Conversations awaiting their first history page
are scanned before deeper pages; the remaining queue is ordered by least recent
attempt. These server workers continue when the client closes. Discovery,
metadata lookup and history all respect retry cooldowns and saved progress. Consecutive top-level creates for one private
conversation are delivered in ordered batches of up to 20 through
`POST /v1/private-deliveries/batch`; the adapter then uses the relay's
trusted-private `POST /events/batch` route. One grant/conversation revocation
fence and one adapter registration lease cover the whole batch, while every
signed event still passes the normal relay ingest pipeline.
For private edits, deletions, and reactions, the adapter's `source_message_id`
is the target Slack message timestamp from `target_source_message_id`. Internal
`slack-event:` and `reaction:` queue keys remain unchanged for deduplication;
`delivery_id` identifies the individual adapter operation. A newly created
message continues to use its own Slack timestamp.
Optional author avatars are checked against the adapter's HTTPS Slack CDN and
Gravatar host rules at delivery time, including cached profiles and batches.
An unsupported or malformed avatar is omitted so it cannot reject the message.
After a completed authoritative recovery scan, absent legacy failed rows without
a permanent-failure flag become content-free superseded tombstones; a missing
JSON key must be handled explicitly rather than treated as Boolean false.
During a rolling deployment, a backend that reaches an older adapter falls
back to the same deterministic single-delivery endpoint; an adapter that
reaches an older relay returns a retryable upstream failure until the relay is
updated.
Backfill status is complete only after every queued history delivery completes;
transient dead rows are safely repopulated from Slack, while a permanently
rejected adapter delivery stays fenced until explicit backfill, renewed consent,
or the narrowly verified legacy reaction compatibility recovery documented below.
New API callers that omit a history choice default to 30 days.
Members can explicitly choose 7 days, 30 days, or **all available history**
(`history_days: 0`). Zero is honored only with the new
`slack-chat-v5-all-available-history` consent; legacy zero-valued grants remain
bounded until the owner opts in. The configured maximum still caps bounded
7/30-day imports, without silently widening their consent. The legacy
`backfill_all` action remains a bounded compatibility alias. Initial all-history
scans omit `oldest`; bounded imports always supply it. The
idempotency key prevents duplicate deliveries. A queued or failed backfill row
that ages past the rolling cutoff is completed as a content-free tombstone
instead of being sent or retried. Periodic source reconciliation rehydrates any
current row that an older importer incorrectly classified as outside the
window.

For bounded imports, discovery checks source activity before creating a new
mirror, loading its participant profiles, or queuing history. Known latest
message/reply timestamps are used directly. When absent, `conversations.info`
and, if necessary, one `conversations.history` result with `oldest` set to the
chosen cutoff establish activity. Only timestamps are cached in the existing
connection cursor: recent checks for five minutes, quiet checks for one hour,
scoped to the exact grant, OAuth generation, consent generation, owner,
workspace and history window. Unknown/error results are never cached as empty.
Slack does not offer a last-active filter on `users.conversations`, so directory
pagination is still necessary. A throttled page saves its completed prefix and
resumes at the unfinished conversation after the shared Retry-After cooldown.
Nested member pages, completed membership and sanitized profile lookups also
checkpoint independently in that connection cursor. A deferral resumes the
next member/user-list page or missing individual profile instead of repeatedly
spending quota on the first page. These checkpoints are scoped to the exact
grant, OAuth/consent generation, selected window, conversation and discovery
cycle. Partial membership is never published; it expires after one hour, while
a completed membership snapshot expires after five minutes. Expiring membership
does not discard profile progress. Current consent, verified devices and final
registration authority are still checked before provisioning. A concurrent
membership update, retirement or room-boundary change invalidates cached
membership and fences any in-flight directory write. Budget deferrals
use the provider's actual retry delay and the existing fair owner rotation;
ordinary failures retain their separate backoff. No quotas are raised.
Durable discovery dispatches at most once per second per worker, including when
idle, and successful partial-directory turns become eligible after one second.
The existing workspace/owner rotation, per-grant leases and shared provider
admission still choose when actual source requests may run. Provider cooldowns
and ordinary-error backoff are never shortened. Legacy discovery and adapter
registration-cleanup maintenance retain their five-second cadence. This removes
fixed dispatch idle time; it does not increase Slack quotas or promise an import
completion time.
An owner whose initial directory-list request loses shared-budget admission
keeps its previous fair turn while waiting for the budget deadline. No provider
request has run in that case. A successful list followed by a nested deferral,
or an actual provider rate-limit response, consumes the turn normally. This
prevents a one-second worker cadence from repeatedly favoring the same owner
at a three-second shared admission boundary.

Existing quiet mirrors still refresh their membership/device boundary; their
stored history remains available without scheduling regular archive scans.
Staged live events bypass quiet-activity suppression so a conversation can
become active again. The clients default private channels, group chats and DMs
to 30 days of source/local message activity, preserving pinned/starred, unread,
and currently open conversations. Public community channels remain browsable.
“Show older” reveals already imported conversations and does not widen import
consent. Importing previously unmirrored older conversations requires the
explicit all-history option. Older stored messages are not deleted by this
inbox visibility policy.

Recent replies on old roots count when exposed through Slack activity hints or
live events. A missed reply on a root outside the history window is subject to
the recovery limitation below; a one-message activity probe is not a complete
thread-history scan.

The backend also starts an hourly reconciliation and requests one after Slack
reports `app_rate_limited`. These refresh requests preserve an incomplete
archive scan's durable cursor. After an all-history import completes, refresh
scans cover the most recent 30 days plus any gap since the latest imported
source timestamp, with a one-day overlap. A content-free queue marker saves
that boundary even for an empty conversation, so reopening it does not restart
an entire archive scan. Delivery and history pages advance `latest_synced_ts`
monotonically; delivering older archive pages cannot move recency backward.
Choosing a wider history scope preserves that latest timestamp while resetting
only the older-page cursor. A recent refresh cannot infer deletion of replies
whose roots are outside its scan boundary; signed deletion callbacks remain
authoritative for those threads. All-history refreshes retain the original
thread relationship even when the root predates the recent refresh cutoff. A message that disappeared from an
otherwise complete bounded scan is mirrored as a delete. Slack history may
truncate the actor list on a reaction (`count` can exceed `users.length`), so
absence from history is deliberately **not** treated as a reaction removal;
only a signed `reaction_removed` Events API callback is authoritative.

This deployment does not configure an app-level token with
`authorizations:read`. Private callbacks are therefore routed only to the exact
user installation identified by Slack's signed `authorizations`/`authed_users`
fields; the backend never copies a DM body into unrelated workspace owners as a
fan-out shortcut. Slack may represent additional installations behind
`event_context`; complete one-callback multi-owner fan-out would require the
separate `apps.event.authorizations.list` contract and credential. The current
production deployment has one active owner grant. If multi-owner live fan-out
is enabled later, add that app-level contract before claiming immediate parity
for every owner (bounded reconciliation remains the recovery path).

All active verified MLAI Chat device keys are included in a one-to-one mirror,
alongside the counterpart shadow key. Revoked keys are removed on the next
discovery. MPIMs and private channels use one conversation-specific synthetic import
identity, leaving room for up to eight verified owner devices within the relay's
nine-key transport limit. Signed Slack provenance preserves each message author.
Private-channel size therefore does not grant other Slack members relay access.
Status/start responses report if an owner has more devices than fit. An active preferred identity is never
silently rebound; a revoked or otherwise inactive preferred device is repaired
atomically to the authenticated verified device (or the newest active device in
worker discovery), marks every destination participant set due for
re-provisioning, and requeues Slack history for the new private destination.
Private registration sends these included owner-device keys separately as
`callback_author_pubkeys`; every callback author must also be a conversation
participant. The adapter polls each private channel only for that registration's
callback-author keys, so one owner's device authorization cannot broaden
another channel's callback scope.
Device recovery retains its retry hint when a room is cooling down. While an
owner-consented private directory sweep is incomplete, that idle turn advances
one directory page; after the sweep, the cooldown does not trigger repeated
full Slack listings. The room is retried when its cooldown expires.

Every private-registration POST has a distinct, content-free durable attempt
row written before adapter I/O. The row binds the exact consent generation,
Slack participant set, destination key set, callback-author key set, and any
returned channel ID. Ambiguous, superseded, and interrupted attempts remain
retryable until their deterministic adapter registration is reconciled and
deleted. Consent resume, participant replacement, and device reactivation stay
fenced while earlier cleanup is pending, so a delayed POST or DELETE cannot
silently replace or remove the current registration. Registration-control rows
never enter the normal private-message delivery worker and contain no message
body.

Community Chat exposes these owner-authenticated endpoints:

- `GET /api/v1/community-chat/slack/` returns delivery-aware backfill (including
  imported and queued message counts), identity-repair, device-capacity, and
  history scope (`history_scope: "recent" | "all"`) and delivery-aware progress.
- `GET /api/v1/community-chat/slack/users/?q=...&limit=...&cursor=...` searches
  internal human Slack users. It excludes deleted, bot, app, Slack Connect, and
  owner rows and never returns email addresses or OAuth tokens.
- `POST /api/v1/community-chat/slack/dms/` accepts `slack_user_ids` containing
  one to eight non-owner IDs, calls `conversations.open`, provisions the exact
  private MLAI conversation, and returns its participant public keys and
  sanitized profiles. The owner key always comes from the authenticated active
  verified Community Chat device; body-supplied owner keys are ignored.
  Public Roo may be one of the recipients of a group DM (never another bot)
  while `COMMUNITY_CHAT_ROO_GROUP_DMS_ENABLED` is on; the owner must have AI
  sharing consent, and Roo's replies in that group DM are mirrored. If Slack
  refuses to add Roo, the 400 carries `code: "roo_group_dm_refused"`. Brief
  shared-budget waits (up to 4 seconds in total) are absorbed before answering.
- Clients can opt in with `resumable: true`. Enable
  `MESSAGE_SYNC_DM_COMPOSE_ENABLED` on bridge workers before web servers.
  The default is off and legacy opens stay synchronous. A busy connection
  returns HTTP 202 with `state: waiting` before any work is queued. Repeat
  the original request in this case. HTTP 202 with `state: provisioning`
  includes a `request_id`. Poll the same endpoint with `resumable: true`,
  `action: compose_status`, `recipients` and `request_id`. Omit the ID to
  recover a lost first response. This lookup never enqueues work.
  The Slack connection's sync cursor holds up to eight intents for three
  minutes. The last sixteen results are reusable for five minutes. Matching
  requires the same recipients, workspace, consenting owner, OAuth generation
  and verified device. Workers never replay an interrupted claim automatically.
  HTTP 409 requires explicit user action. HTTP 200 with `state: ready`
  returns both conversation IDs and the display name. Verify relay membership
  before entering the room. Opening a room sends no message and does not wait
  for history. For rollback, disable web admission first and let the workers
  finish pending claims before disabling the worker flag.
- On the same endpoint, `action: delivery_receipts` accepts `channel_id` and
  up to twenty hex `event_ids`. The `deliveries` map reports `pending`,
  `confirmed`, `stopped` or `unconfirmed` for the authenticated device's own
  creates in the current room audience. Only a completed record with a Slack
  timestamp confirms delivery. Missing evidence never authorizes a resend.
  This action works independently of the compose flag.
- `MESSAGE_SYNC_DM_PRIORITY_ENABLED` defaults off. Enable on web and workers
  together to let background pages yield briefly during interactive work,
  bound history read timeouts, prefer outgoing private deliveries and settle
  a matching Slack owner echo before retry. Disable to restore the prior
  scheduling policy.
- When MLAI's own Slack request budget defers a call (or Slack itself returns
  429), both `slack/users/` and `slack/dms/` answer `429` with
  `{"error": "slack_rate_limited", "retry_after_seconds": N, "detail": "..."}`
  and a `Retry-After` header, never a 500. `detail` is a sentence the client can
  show as-is.
- `PATCH /api/v1/community-chat/slack/` accepts `pause`, `resume`, `backfill`, and
  `refresh_channel`. `backfill` accepts `history_days: 0` only as an explicit
  all-history selection and records the v5 consent. The legacy `backfill_all`
  value remains a bounded compatibility alias for older installed clients.
- `PATCH .../slack/` with `action: "refresh_channel"` and `channel_id`, or
  `GET .../slack/?channel_id=...`, returns only a mirror provisioned for the
  authenticated owner/device. Fields are `status` (`syncing`, `complete`,
  `error`), `history_days`, `history_scan_complete`, `last_synced_at`,
  `imported_messages`, `queued_messages`, `failed_messages`, and
  `source_archived`. Scanning complete alone does not mean message delivery is
  complete. Rapid repeated opens share a refresh; they never reset a partial
  scan.
- `DELETE /api/v1/community-chat/slack/` revokes local consent and Slack token
  access, erases queued private bodies, then makes one best-effort call to the
  adapter's authenticated, idempotent
  `DELETE /v1/private-conversations/{channel_id}`. Success means that the local
  privacy boundary is durable. Every provisioned mirror is recorded in a
  content-free durable cleanup ledger; any remaining registrations or adapter
  failures are retried by periodic reconciliation without restoring Slack
  access or retaining message bodies.
- `POST /api/v1/community-chat/messages/delete-slack-origin/` accepts the
  mirrored Buzz event ID and a caller-generated idempotency UUID. It verifies
  the active MLAI device and linked Slack author, then uses that member's
  connected Slack user token to delete the Slack source message. The signed
  Slack deletion callback remains authoritative for removing the mirrored
  event; requests and provider outcomes are retained as content-free audit
  records.

Private delivery retries are direction-specific: Slack-origin rows retry only
through MLAI Chat, while MLAI-origin rows retry only through Slack with a stable
UUID `client_msg_id`. Discovery and history maintenance run independently from
the delivery retry loop. Adapter provisioning occurs for discovery, explicit
start, or participant changes rather than as a fleet-wide periodic refresh.

### Deleting a channel post or reply

An [authorised admin or committee member](community-chat-administration.md#channel-message-deletion)
can call `POST /api/v1/community-chat/messages/moderate-delete/` with their
account session on a verified device. Supply exactly `channel_id` (Chat room
UUID), `buzz_event_id` (64 hex characters) and `idempotency_key` (UUID).
Keep the key for retries of the same operation. The server resolves the Slack
workspace, channel and exact message timestamp from the stored mapping in
either direction. It never substitutes a thread timestamp for a reply.
Private Slack conversations, held or disabled mappings and stale Members
audiences are excluded.

* For an unmapped native message or a provably unsent Community or Members post the
  response is 200 with `status=local_only` and `origin=native`. A missing
  link in a mapped room normally returns 409 `slack_mirror_pending`. Both
  deletion and the sender receipt require evidence of a terminal create
  with no dispatch or a matching `not_sent` attempt. An ambiguous attempt,
  conflicting evidence or a changed mapping cannot authorize local deletion.
* For a linked message the service requires a positive Slack response with
  the same channel and timestamp. Success returns 200 with `request_id`,
  `origin` and `status=succeeded` or `already_deleted`. A 202
  `processing` response gives no permission to remove the Chat copy yet.
* For `origin=slack` the service queues bridge removal. For `origin=native`
  the client submits one signed kind 9005 for the same room and event. If
  Chat removal fails after Slack succeeds, retry with the same account.
  The stored provider receipt lets the second step resume without another
  Slack delete. A timeout or `message_not_found` alone cannot prove success.
* A device or role denial returns 403. Handle `slack_reauthorization_required`
  by reconnecting Slack. A Slack refusal or unverified link leaves Chat
  unchanged. A 503 `slack_mirror_delete_pending` means Slack succeeded and the
  service needs a retry to queue Chat removal.

By default the service uses the acting member's Slack user grant with
`channels:read`, `chat:write` and permission to delete the target in Slack.
On `slack_reauthorization_required`, open the supplied `connect_url` and
ask the member to retry the deletion after returning. This signed handoff
requests only those two user scopes in the configured workspace. It rechecks
the originating Chat session, verified installation, current role and Slack
account ownership. It neither imports private history nor retries the delete.
Where there is no bridge identity, only this dedicated grant can establish
the acting Slack account. An ordinary connector token cannot replace it.
A revoked or conflicting identity blocks this recovery. Each attempt checks
the live Slack identity and public channel before deleting.

To delegate that action in specific public channels, configure
`SLACK_CHAT_MODERATION_CHANNEL_IDS` (comma-separated channel IDs),
`SLACK_CHAT_MODERATION_USER_ID`, `SLACK_CHAT_MODERATION_APP_ID` and the
secret `SLACK_CHAT_MODERATION_USER_TOKEN` for an approved Slack workspace
administrator. The deployment installs these only for the web API. Clearing
the allowlist removes the delegated grant. Check the existing workspace
binding, live public channel and user identity before enabling any room.
The service records the acting MLAI account and Slack actor using the
existing deletion audit model. There is no schema change.

### Public channel mappings

Public MLAI Chat mappings are created and maintained by authorized member
inventory, channel lifecycle events and the member-sync refresh queue. The
fifteen existing Community rooms retain their registered IDs and audience;
new eligible channels become Members rooms. Use the channel admin's **Mirror**,
**Hold** and **Exclude** actions for an operator decision. These actions queue
revalidation and never authorize access without current grant and membership
evidence. Production deployment no longer upserts a fixed mapping, and the
one-off tech-volunteers provisioning workflow is retired.

The separate Discord integration retains `upsert_discord_bridge_channel` with
the existing Discord URL/ID arguments. It cannot create a MLAI Chat mapping or
replace an existing Chat room with a Discord destination.

The durable `bridge-worker` maintains history discovery and recovery itself.
Its bounded history lane seeds at startup and every five seconds; a failed
seeding turn is retried independently of history page progress. Deployment
verifies the new container's durable lanes with
`message_sync_status --check --local-worker`. The duplicate `bridge-reconciler`
service and old polling command are removed. Deployment of this removal requires
recorded confirmation that the prior container has been retired; do not leave an
orphan process when withdrawing its Compose definition. The normal worker also
owns bounded repair jobs; see [member-authorized repair](slack-member-repair.md).

A failed code-only release restores the previous runtime's owner-inventory
setting along with its image. An incomplete schema transition still keeps all
writers stopped; this cleanup changes no schema.

After investigating an exhausted delivery, replay it without changing its
idempotency identity:

```sh
python manage.py requeue_community_bridge_delivery 1234 --confirm
```

If the relay's audited rejection log proves that an otherwise valid delivery
was rejected only because its deterministic event timestamp is stale, and the
operator has separately verified that no destination event or message link
exists, refresh the timestamp explicitly while preserving the durable delivery
ID:

```sh
python manage.py requeue_community_bridge_delivery 1234 \
  --confirm \
  --refresh-event-timestamp \
  --confirm-stale-relay-timestamp \
  --confirm-no-destination-event
```

Never use timestamp refresh for an ambiguous timeout or after a destination
link exists; normal retries retain the original timestamp and signed event ID.

## Chat import API and rollout

Public channel history, private import and permission to send public content
to Slack are separate. `GET /api/v1/community-chat/slack/` returns
`device_verified` for the current account key even with no private grant.
`identity.authenticated_device_matches` compares with the preferred Slack
identity key. A different verified device can still post. Check the actual
delivery receipt before telling someone that Slack rejected a post.

The Chat import ticket binds the initiating account, its Chat session when
present, the history window and the separate inventory choice. A different
website login in the browser cannot replace the ticket owner. The OAuth
callback checks the configured `MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID`, user
scopes and conflicting account or grant ownership before saving the user
credential. An email match never transfers Slack ownership. Generic and
message-deletion OAuth returns cannot initiate private history import. Open
a fresh connection from Chat if a pre-upgrade import link has expired.

A successful import redirects to `/home?slack=connected` with the selected
history options. Failure returns `/home?slack=error&slack_error=<code>`.
The app that opened the browser can poll the nullable `activation_error`
field for up to ten minutes. It can be `device`, `identity_conflict`,
`permissions` or `other`. Starting a new attempt, successful activation and
disconnect clear it. The diagnostic is a cache hint only. A stored credential
(`connected`) can exist without an active mirror (`enabled`) and discovery
can still be pending after activation. A failed direct activation returns
HTTP 409 with `error=slack_activation_failed`, `activation_error` and a safe
`detail`. Review the signed-in accounts before retrying a conflict. Use
`refresh_permissions: true` to reopen Slack authorization. Never disconnect
a member automatically.

The existing authenticated `GET /api/v1/community-chat/slack/` response adds
`discovery_pending`, `private_channels_enabled`, and `channel_catalog` entries
of `{channel_id, kind, last_message_at, source_archived}` (`im`, `mpim`, or `private_channel`). Only mirrors
provisioned for the caller's verified device appear in that catalog. Clients
use source type rather than relay participant count to classify chats. The
nullable ISO UTC `last_message_at` is the latest known Slack message timestamp,
not the import or channel update time. Discovery reads `conversations.info`
when the directory omits the latest marker; only its timestamp is retained.
Catalog timestamps allow clients to sort pending imports, while newer live
message activity takes precedence. Group avatars exclude `is_owner` participants;
1:1 avatars come from the counterpart, never the owner's other device profiles.

`POST` accepts `{"history_days": 30}` (default), `{"history_days": 7}`, or
`{"history_days": 0}` with explicit all-history consent. Other values return 400. It either activates the existing sufficiently scoped user
connection or returns the user OAuth authorization URL. The signed OAuth
return state preserves the chosen window and private-channel consent. Old
connections must explicitly reconnect for `groups:read` / `groups:history` and
`slack-chat-v4-private-channels` consent. Generic connector callbacks do not
silently broaden consent. Updating the same active account keeps existing
registrations and queues discovery instead of synchronously deleting them.

`PATCH {"action": "backfill", "history_days": 30}` expands the import. Omitting
the window preserves the existing grant's window, including for the legacy
`backfill_all` action. Pause, resume and disconnect remain supported. Disconnect
erases credentials, queued private bodies and source names, retaining only
content-free conversation-type fences to prevent late private events from
falling into a less restrictive route.

No new migration is required: connector metadata stores the owner-scoped
catalog. Release the bridge adapter (private Slack IDs may begin with `C` or
`G`), backend worker/API, and updated clients together. Add `message.groups`
subscriptions and reconnect a controlled test account before a live pilot.
No deployment or pilot is implied by this implementation. The one-minute
objective is first useful results, not a guarantee that every conversation's
history has finished. Slack plan retention, missing scopes and API rate limits
still apply. Archived and external Slack Connect conversations, bot messages,
and unsupported Slack system events retain their existing exclusions.

## Slack thread recovery

Use `message_sync_repair --workspace-id T… --channel-id C…` for a database-only
preview. Up to twenty explicit `--thread-ts` values select bounded thread jobs;
`--apply` queues the same durable member-authorized worker after operator review.
It does not fetch Slack during planning, replay messages directly, reset cursors,
rewrite historical avatars/mentions or recreate orphaned events. Current reader,
consent, membership, source, audience and provider-budget fences apply when the
worker executes. See [member repair](slack-member-repair.md) for limits and the
supported recovery procedure. The old thread replay workflows are removed.

Run the live staging matrix and capture durable, content-free evidence with
[`mlai-chat-bridge-staging.md`](mlai-chat-bridge-staging.md). The final database
check is:

```sh
python manage.py verify_community_bridge_staging \
  --slack-channel-id C0123456789 \
  --slack-message-id 1785550000.000100 \
  --buzz-event-id 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
```

The deployment, production-settings, backup/restore, security-review, and
rollback gates are in
[`mlai-chat-release-runbook.md`](mlai-chat-release-runbook.md).

## Verified identity links

Identity links are optional presentation metadata. A bridged Slack message is
still signed by the dedicated bridge key, never by the linked human. The stable
key is `(Slack workspace ID, Slack user ID) ↔ Nostr public key`; display names
are mutable labels only.

Before creating a link, an operator must independently verify control of the
Slack account and the Nostr key—for example, an authenticated MLAI/Slack
account check plus a fresh signed Nostr challenge. Put only the non-secret audit
or ticket reference in the command; never put the challenge secret, private
key, token, or email address there.

```sh
python manage.py verify_community_bridge_identity \
  --slack-workspace-id T0123456789 \
  --slack-user-id U0123456789 \
  --buzz-pubkey 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef \
  --display-name "Example Member" \
  --verification-method operator_attested \
  --verification-reference MLAI-1234 \
  --confirm-dual-control
```

Revoke immediately when either account is disconnected, compromised, or
reassigned:

```sh
python manage.py revoke_community_bridge_identity \
  --slack-workspace-id T0123456789 \
  --slack-user-id U0123456789 \
  --reason "account disconnected"
```

## Standard emoji data

`integrations/services/community_bridge/slack_emoji.json` pins the same
`@emoji-mart/data` 1.2.1 / Unicode 15 native catalog used by MLAI Chat. The codec
in `integrations/services/slack_emoji.py` translates both directions, including
skin-tone suffixes, while preserving bounded workspace custom shortcodes.
Workspace-specific image assets still use the existing custom-emoji transport;
this catalog contains Unicode glyphs, not workspace images.
Regenerate using `python scripts/generate_slack_emoji.py /path/to/@emoji-mart/data/sets/15/native.json`.
Verify without a database using `python -m unittest integrations.tests_slack_emoji`.


## History consistency audit — 10 September 2026

The directory, backend import queue, and relay history are distinct stores.
Provisioning a directory entry means the owner's devices can address its private
relay destination; it does not mean Slack history has been fetched or delivered.
Clients must show importing/retrying status instead of interpreting a temporarily
empty relay response as an empty Slack conversation. Routine reads use the relay
and a scoped client cache, rather than waiting for Slack history HTTP calls.

The backend persists each list-page checkpoint in connector state. Main history
uses a persisted oldest timestamp; thread replies use per-thread cursors bound to
the same consent, registration, participant boundary, and scan epoch. A page is
queued atomically and released immediately. A repeated/non-progressing main or
reply boundary now raises a retryable import error; it cannot run forever or
falsely mark the conversation complete. Queue bodies remain encrypted until
relay delivery, then are erased. Content-free delivery receipts preserve
idempotency and progress. Relay storage is the durable message read model.

The all-history selection covers supported owner-readable Slack IMs, MPIMs,
and private channels, including archived readable memberships. Historical
messages and reactions by former members or bots in groups use the existing
conversation import identity while preserving source author IDs and available
names/avatars. They never add those people to the relay audience. One-to-one
DMs retain the exact owner/counterpart boundary. Slack Connect remains excluded.
Public channels use the separate explicitly mapped bot bridge; owner consent
never publishes private history into those shared channels.

Validation for this change ran 57 database-free tests covering consent upgrade,
legacy consent preservation, archive cursors, recent refresh boundaries, expired
queues, delivery-aware status, author/audience separation, archived write
rejection, and pagination failures. The runner forcibly disabled both database
connections and network access. No migration was created or applied, and no
production integration was exercised.

Remaining operational and parity gaps:

- A shared cache stores Slack cooldowns by workspace and method, but a
  `Retry-After` also pauses the process-wide history loop. Rate limiting in one
  workspace can therefore delay another workspace. Multiple worker processes do
  not share a proactive request budget; they share only the response-driven
  cooldown. Replace this with a shared per-workspace/method token budget before
  scaling worker replicas. The current loop paces a history call every 1.2
  seconds, plus actual I/O and persistence time. Discovery and profile calls
  consume their own method quotas. Completion time is not a guaranteed day.
- After an initial all-history scan, a missed Events API callback for a new reply
  to an old thread root can fall outside the recent history scan. Completed
  thread checkpoints are currently discarded. A follow-up should retain a
  content-free registry of known roots and rotate durable replies checkpoints
  through them under the same quota, with a persisted fairness cursor. This
  requires database integration tests before claiming complete offline recovery.
- Bot-origin live callbacks retain the existing bot filtering (Roo is the
  deliberate exception). Group bot history is recovered by history scans;
  immediate bot-message parity is not claimed. Archived history remains readable
  but cannot be sent to Slack; old clients should upgrade to display the
  `source_archived` state before editing or composing.
- Scope/retention restrictions in Slack still limit what can be read. Public
  channel history requires its independently reviewed mapping/import path.
- Actual worker deployment, queue age, Slack app rate tier, and relay read latency
  were not inspected against production. Validate these with aggregate
  instrumentation before asserting production completion or full Slack parity.

### Native image requests and account unread state (September 2026)

The authenticated `link-preview/image/` endpoint accepts image-only `Accept`
headers, including the header shipped in iOS 1.0.0 (19). Binary success responses
retain their validated image MIME type; authentication and download errors remain
JSON. Slack timeline images use an uncropped `thumb_1024` (or the next available
720–1024px rendition), with the animated original retained for GIFs.
`?slack_file=F…&original=1` retrieves full resolution for the viewer. Authorization
is checked before either cache; account/workspace scopes and rendition keys remain
separate. No Slack credential or private download URL is returned to clients.

### Public link preview fetch budget (November 2026)

Public (non-Slack) page and image previews are cached server-side by normalised
URL for six hours. Each fetch has a whole-request deadline across redirects and
the body (8 s for a page, 10 s for an image) on top of the 3 s connect and 5 s
read timeouts per hop. A page read stops once `</head>` has arrived, so
metadata in the document body is not used. A failure that a retry cannot fix
(not an HTML page, over the size cap, or an unsupported image type) is cached
for 30 minutes; other failures stay at 60 seconds. DNS and public-network
validation still run before every cache read.

### Slack file previews, playback and downloads (November 2026)

For a Slack file the member can see, `link-preview/` adds `file_kind` (`image`,
`gif`, `video`, `audio`, `pdf`, `document`, `spreadsheet`, `presentation`,
`snippet`, `email`, `canvas`, `archive`, `external` or `file`), plus `filetype`,
`pretty_type` and `size` when Slack reports them. Kind-specific fields:
`duration` (video, audio), `width`/`height` (video poster or image original),
`waveform` (audio, up to 200 samples 0–100), `preview_text`/`preview_lines`
(snippet, spreadsheet, email: plain text, at most 60 lines / 4,000 characters,
control characters removed; Slack's HTML highlight is never returned) and
`email_subject`/`email_from`. Video posters use `thumb_video`; PDFs and other
documents use Slack's page thumbnail as `image_url`. GIFs larger than the 10 MB
proxy limit fall back to Slack's static rendition.

`file_url` is present for every non-external file. `GET link-preview/file/?slack_file=F…`
(account-authenticated) re-checks file access and returns `stream_url`, a signed
URL bound to the caller's MLAI Chat session that expires after six hours.
`GET link-preview/file/stream/?token=…` serves at most 4 MiB per request as
`206 Partial Content` with `Content-Range`. Video prefers Slack's `mp4`
transcode and audio its `aac` transcode, served with their media type; every
other file is served as `application/octet-stream` with `Content-Disposition:
attachment` and a sandbox CSP. Each range re-validates the session, community
access and Slack file authority, and is capped at 240 requests a minute per
session. Clients mint the URL when playback or a download starts and download
files as consecutive ranges.

`GET slack/?read_state=1&cursor=0` returns `channels`, `next_cursor`, and
`retry_after_seconds`. Each channel has `available`, `last_read`, `latest_ts`,
`is_unread`, `unread_count`, `count_source`, and `fetched_at`. Missing source state
is unavailable, not zero. `channel_ids=<up to four comma-separated MLAI IDs>`
prioritizes visible rows without waiting for a large directory scan. The service
uses the requesting member's Slack user token and existing consent/device fences;
it never substitutes a bot's read cursor. Public mappings also require source
membership, and private mappings remain restricted to the provisioned device.
Status includes `public_unread_needs_reauthorization` when an existing private
chat grant lacks `channels:read` or `channels:history`. Private DM read state
continues while the member updates Slack permissions. A new connect request
with that scope gap starts OAuth instead of silently reusing the old grant.

A shared Slack budget deferral or cooldown returns HTTP 200 with completed
snapshots and `next_cursor` pointing at the first unfinished target. The response
retains cached bootstrap badges and includes the retry delay. If a group's history
lookup pauses after its info lookup, that group remains unfinished; no empty or
zero-count snapshot is fabricated. Authorization failures still reject the read.

Unread cursor sweeps include the full authorized directory, including old or
unknown-activity conversations. The 7/30-day history window limits message-content
probes, not unread eligibility. Device provisioning and consent checks still apply;
undelivered or unmapped conversations contribute to incomplete coverage without
exposing their identities. Explicit mark-read operations retain the same authority
checks and only acknowledge a source timestamp observed in the client's viewport.

Snapshots record `fetched_at` before the source read request starts, so a slow
read cannot overwrite a newer acknowledgement. Join, leave, topic and other
control messages never become a readable latest-message frontier.

Source cursors use Slack's microsecond timestamps. IM and MPIM counts use
`unread_count_display` when Slack supplies it. Other channel/group badges
inspect an unread source history page. This avoids
waiting for the message import, and completed private delivery bodies are
intentionally erased. This probe respects the grant's history window and
stores only cursor/count metadata. Thread-only replies and the owner's own
messages do not create ordinary channel unreads. A truncated/consent-limited page
returns an unknown numeric count rather than claiming a complete total.

With `MESSAGE_SYNC_ENABLED`, the independent `read_state` worker lane refreshes
snapshots while all clients are closed. It rotates workspaces and owners under
durable 120-second leases in the existing connector cursor, then resumes each
account by stable Slack conversation ID. Only active consent and currently
verified/provisioned devices qualify; old/out-of-window conversations remain
eligible so persistent unreads are not lost. A budget pause retains the target and provider Retry-After;
a source error advances past that target so it cannot stall the whole account.
Group info/history pauses retain only allowlisted cursor metadata through the
reported retry delay plus 30 seconds, capped at 120 seconds from the original
source observation,
never message text. Expired worker claims and changed consent reject provider
calls and cache writes.

The client endpoint reads the shared account cache only and returns all known
snapshots in one response (`next_cursor: null`, `retry_after_seconds: 10`). Opening
multiple clients therefore does not multiply Slack requests. Missing snapshots
remain unknown. `authorized_channel_ids` gives the current target set, excluding
confirmed source nonmembers/external channels. Clients remove those old badges and
revoked targets but retain a known snapshot omitted by a cold cache.
`read_state_coverage` reports `complete`, `fresh`, `discovery_complete`,
`expected_channels`, `available_channels`, `excluded_channels`, `pending_channels`,
and `checked_at`. Coverage requires finished discovery, no pending provisioning or
scope gaps, and a source result for every eligible conversation. Only an explicit
source membership/external-channel exclusion (`available: false, excluded: true`)
counts as resolved; a missing or unavailable cursor never counts as read. Freshness
requires every resolved source check to be at most 120 seconds old.
`snapshot_complete` remains an alias of coverage completeness. Neither field means
message import has finished. Unread target scans reuse the authorized grant and
source catalogue without evaluating import-delivery/coverage subqueries per room.
Clients apply coverage only from a complete-directory
response, never from visible-row responses or read receipts. They retain known
unreads while showing checking/updating until the directory is complete and fresh.
Cache retention is 24 hours; the worker rechecks snapshots after
60 seconds, with actual freshness dependent on directory size and shared API
capacity. Visible rows use the same source snapshot as every other device.
Deployments with message sync disabled retain the legacy foreground pagination.

`conversations.info`, `users.conversations` and `conversations.mark` use Slack's
documented Tier 3 allowance (one admission per 1.2 seconds).
`conversations.members` and `users.info` use Tier 4 (one per 0.6 seconds).
All allowances are shared by app/workspace/method; Retry-After always wins. The worker
health check now requires a fresh `read_state` heartbeat too.
These are polled snapshots, not Slack's first-party real-time unread feed. Custom
Slack notification preferences and subteam notification counts are not exposed
by this API, so complete first-party badge parity cannot be guaranteed.
See [Slack conversations.info](https://docs.slack.dev/reference/methods/conversations.info/)
and [Slack's RTM availability](https://docs.slack.dev/tools/node-slack-sdk/rtm-api/).

### Opening owner Slack conversations

`POST slack/conversations/open/` resolves an existing readable, device-authorized
mirror without requesting Slack metadata. Acknowledged messages are readable
while older archive pages continue importing. Source-only conversations return
`202 {state: "importing", mlai_channel_id: null, retry_after_seconds: 2}` and queue
one bounded, content-free owner/device intent. Clients open the selected
conversation view immediately and retry this endpoint after its reported delay;
they do not need to load the full Slack directory between the inbox and the chat.
Polling coalesces with the same intent and never resets its provider backoff.

An importing `202` response can additionally contain
`provisional_channel_id: "<room UUID>"`; `mlai_channel_id` remains `null`, and
only `state: "ready"` claims ready history. The provisional field requires a
live importing request for the exact verified device and current inventory
epoch, a live provisioned mirror, and an existing nonlegacy ACTIVE adapter
registration for its room, consent generation, participant hash/Slack audience
and device key. Any pending registration cleanup withholds the field. This
read-only check never creates a legacy registration. Existing clients retain
the importing contract; new clients still verify catalog kind, membership,
consent and epoch before displaying a provisional room. Inventory/catalog
responses are unchanged and continue reporting `ready_for_display: false`.

Inventory items include `openable`, an owner/device-scoped availability hint.
The unread-only directory retains every eligible, known unread independently of
this hint; fresh/provisional unread totals count conversations rather than import
readiness. Out-of-window, closed unimported, unmapped public and errored
conversations may remain visible with unavailable history. Unsupported and
ineligible sources remain excluded. An eligible private
source can still open through the asynchronous import; a ready authorized room
can open immediately. A current-device terminal open failure makes the row
unopenable while that result is retained. Source-wide discovery and
read-coverage totals remain separate, and this hint never grants relay access.

The existing discovery worker handles one targeted open before enumerating the
owner's directory. It rechecks the current consent, device verification epoch,
source membership, source scopes and selected history window, then uses the same
private provisioning and resumable metadata logic as discovery. The shared
app/workspace/method budgets and Slack Retry-After remain unchanged. At most 16
intents are retained per owner for 15 minutes; completed provisioning leaves
history to the normal import worker. A partially processed foreground intent
retains its place during backoff so another directory page cannot discard its
member/profile checkpoint. A new intent arriving during a full directory scan
keeps discovery due after that scan finishes.

Successful source validation is also checkpointed for up to 60 seconds under
the same request, source, OAuth, consent, history-window and membership boundary.
Nested provider deferrals reuse only bounded metadata and an activity timestamp;
message bodies are never cached there. Expiry or changed membership requires a
fresh source check. Web and desktop hydrate only the selected authorized room
and its membership/status in parallel, then cache it; opening does not await a
full-directory reload. Mobile already uses the same targeted-room approach.

Requested rooms receive first service on import-priority turns within the
selected owner for five minutes. Ordinary turns retain least-recently-served
background rotation and workspace/owner fairness. A ready response requires
current-room delivery evidence or complete source coverage and publication;
it means the room can be displayed, not that every historical page is loaded.
The separate `history_complete` catalogue field retains the full archive and
delivery qualification. Open requests use their own
`COMMUNITY_CHAT_SLACK_OPEN_RATE` (default 60/minute), independent of Home, snapshot
polling and read receipts. No new schema migration is needed.

### Read freshness and device continuity

`MESSAGE_SYNC_TARGETED_READ_POLLING=false` preserves the current scheduler.
When opted in after inbox client rollout, successful countable public deliveries
also advance the mapped room’s existing `latest_source_activity`. Inbound
deliveries use the Slack source timestamp; MLAI-originated deliveries use the
confirmed Slack destination link. Replies without broadcast, edits, deletions,
reactions and failed deliveries do not advance it. The hook runs after commit
and revalidates the mapping under the existing state-to-mapping lock order.
Private targets retain their existing confirmed `latest_synced_ts` signal.
No owner cursor, unread count, access grant or new schema is fabricated.


Visible-chat requests enqueue bounded metadata-only hints for the background
worker; they do not call Slack. New authorized Slack message activity and known
unreads receive priority. Three priority turns alternate with one oldest-first
background turn; the existing owner/workspace fairness and shared method budget
still govern admission. A failed target has its own 60-second retry fence and
does not pause an entire account. A secondary history/replies quota deferral
pauses only that conversation for at least 15 seconds and its reported delay;
independent DM info requests can continue. Visible hints expire after 90 seconds.
Activity hints remain pending through provider deferrals for current authorized
targets; unroutable targets expire after a five-minute discovery grace period.
Each account retains at most 256 hints. A successful observation consumes only
the matching generation, so a new event during an in-flight request remains
pending. Repeated visibility polls coalesce with pending work.
When no explicit hint is waiting, one priority turn favors a source-only
conversation with activity in the last seven days and no confirmed read
snapshot. Later authenticated source activity also promotes a previously read
snapshot. Mapped targets reuse eligible owner inventory activity, and accepted
public bridge activity advances the existing source frontier without fetching
message history or fabricating owner unread counts. The other two favor known
unreads, falling back to recent unknowns;
the fourth turn remains oldest-first for historical rooms. Source activity
only changes polling order and never assigns an unread badge or expands consent.

The owner Slack conversation inventory also hints at most four eligible,
unrouted conversations from its first page when a verified owner requests it.
Stale known-unread rows and never-observed rows each receive up to two places,
then other stale rows fill any spare places. Existing unexpired hints are left
alone. Later cursor pages do not enqueue refreshes. This GET only reads cached
snapshots and writes bounded worker hints; the worker performs all Slack calls
under the existing per-method budget and rechecks consent, membership and
scopes. A cache age over 120 seconds remains visibly stale. In the inventory
response, `read_state_coverage.observed_complete` means every eligible source
has a known read observation under a complete discovery sweep, even if some
observations are stale. `fresh_complete` requires no stale observations;
`complete` retains the same strict meaning for older clients that use it to
decide whether “All caught up” is safe. Permission-limited or stale discovery
never satisfies any of these completion fields. Coverage also includes
`oldest_observed_at`, `newest_observed_at` and `pending_refresh_count` for the
already cached source metadata. Inventory read items include the same `revision`,
`latest_ts`, `last_read` and `confirmed_at` domain as mapped channel snapshots.
The page's `read_revision` fences pagination so a changing unread directory is
retried without combining different read generations.

The worker persists content-free `progress` under
`message_sync_read_state_v1`: pending hint count/age, unknown observation count,
oldest observation age, last successful observation and secondary-stage retry
timing. These describe scheduling progress, not a guarantee that every room can
stay fresh inside two minutes under a shared workspace budget.

Mobile Chats and Catch up share progressive, deduplicated unread pagination and
the existing foreground polling cadence. Inventory observations can hand off
to local rows before the ordinary snapshot arrives; confirmed or newer local
reads defeat delayed inventory. Authorized unreads without available history
remain counted with an explicit readiness state. Directory loading never
starts broad history imports. The mobile card uses the unified “Threads” label;
its counter intentionally excludes Slack-imported replies. Background checking
details and the source directory shortcut stay out of the unread views, and
ordinary messages use source-neutral presentation.

Every source observation and confirmed write has a monotonically increasing
`revision`. Full directory responses have a separate `directory_revision` under
the same authority lock. Clients reject older responses, including stale unknown
states and stale directories that could restore removed targets. A coalesced
notification outbox uses connection JSON and sends bridge-signed ephemeral kind
20003 to current device keys through `POST /v1/read-state-notifications`. It
contains only recipients and revision. Clients refetch the authenticated backend
snapshot on that hint or reconnect, with foreground polling retained as recovery.
Notification failure retries without blocking source reads or confirmations.

`MESSAGE_SYNC_STABLE_PRIVATE_ROOMS` requires the relay's additive migration 0031
and adapter audience protocol to be deployed first. Its default follows
`MESSAGE_SYNC_ENABLED` when unset; explicitly set false for a staged rollout.
With it enabled, device replacement retains the private room UUID, imported event
IDs and source checkpoints. A bridge-only kind 41014 command compares the exact
current audience and generation before replacing membership. Adapter retirement
rotates the durable relay generation; a late timed-out request cannot reverse it,
even if the device set later returns to its old values. Adapter delivery/callback
leases drain before the transition, and registry persistence fails closed.

Backend registration, consent and verified-device locks still fence each update.
Before promoting a reused room, ambiguous create/reaction deliveries are reconciled
by their stable bridge delivery ID. Found receipts retain the original event ID
and are not sent again with new device tags. Normal human DM membership remains
immutable. Explicit import-window resets and revoked Slack consent retain their
existing reset/erasure behavior. No new Django migration is required.

The 1–2 hour import target must be evaluated against conversation count, message
pages, thread pages, simultaneous owners, observed request rates and Slack's
distribution tier. Thirty days alone is not a size limit. Initial discovery can
need a provider probe for every historical conversation that lacks an activity
timestamp. At 50 requests/minute, 6,433 such probes alone have a lower bound of
about 129 minutes before other users, history pages, retries or throttling.
Extra workers or IP addresses do not increase the shared Slack allowance. Use
the metadata-only capacity tool and production telemetry to report an honest
bound; never present a synthetic replay as a measured fresh-account Slack import.

For example, model four owners sharing one app/workspace, each needing 20
directory pages, 500 info probes, 500 history pages and 100 reply pages:

```sh
python manage.py message_sync_capacity --owners 4 --directory-pages 20 \
  --info-probes 500 --history-pages 500 --reply-pages 100 --import-share 0.5
```

This command performs no provider or database requests. Supply measured workload
counts; its output labels the quota floor separately from an import ETA.

`PATCH slack/` with `{action: "mark_read", channel_id, source_ts}` advances the
owner's Slack cursor through a displayed source message. Successful responses
include `synced`, `last_read`, the server's `confirmed_at` timestamp and the same
`channels` snapshot made immediately available to every device. A proven later
unread retains an indicator with an unknown numeric remainder. An ambiguous head
(including the owner's own post or an ordinary thread reply) returns unavailable
state and requests a fresh source check; clients retain their prior snapshot
instead of inventing zero. Clients compare snapshot revisions when merging
responses, falling back to `max(fetched_at, confirmed_at)` for older servers.
Confirmed acknowledgements reject snapshots fetched before confirmation;
a subsequent source cursor regression can represent an explicit Slack mark-unread.
With durable sync enabled, an authenticated read intent is saved to the existing
connection cursor before source I/O, coalesced per device to its highest requested
timestamp. Exact device ID and verification generation prevent same-key
re-enrollment from replaying old reads. Revoking a device does not discard another
device's lower valid frontier.
Budget pauses return `{synced: false, pending: true, retry_after_seconds: ...}`.
Pending intents never clear badges. A failed intent backs off independently and
cannot starve other unread refreshes. The background unread lane retries them even
after the app exits and removes only the confirmed generation/frontier. Retries
revalidate consent, OAuth identity, write scopes and the requesting verified
device; obsolete intents expire after seven days. No message body is retained.
An in-flight older source fetch cannot overwrite a confirmed read. Ordinary
client polling picks up peer confirmations within its ten-second poll interval
when the service is reachable; this is bounded polling, not a websocket push.
A newer source cursor
is never moved backwards. Missing write scopes return
`{synced: false, needs_reauthorization: true}` without writing to Slack. Existing
IM/MPIM grants already request `im:write`/`mpim:write`; reconnecting Slack now also
requests `groups:write` and `channels:write` for channel read positions. Source
read failures retain the app's local acknowledgement. No schema migration is
required.

`PATCH slack/` also accepts `{action: "mark_unread", channel_id}`. It checks
the same owner/device and Slack membership authority, reads a bounded source
history page, and moves the cursor before the newest visible post by another
person. It cancels older queued read receipts under the same owner lock before
publishing a new source revision. When Slack has no eligible post, its cursor is
unavailable, or older history is needed to locate the prior message, the call
fails without claiming a successful unread. This action is synchronous; a
provider rate limit leaves the previous state intact for the user to retry.

For an owner-directory conversation without a usable MLAI room,
`PATCH slack/conversations/` with
`{action: "mark_read", slack_conversation_id}` acknowledges the server's latest
observed visible Slack message. It requires an active grant, metadata consent,
a verified device, an eligible owner inventory row, source scopes and live
Slack membership. An unknown frontier returns
`inventory_read_state_unavailable` (409) rather than inventing a cursor.
Successful and queued responses use the same durable read receipt and
cross-device snapshot revision as a routed room. The request contains no
message body or client-selected timestamp. Opening the directory alone does
not acknowledge messages the user has not viewed.
The same owner-directory endpoint accepts
`{action: "mark_unread", slack_conversation_id}` and applies the same source
cursor operation to a verified eligible row.

Connected clients may POST `refresh_permissions: true` with their current
`history_days` to obtain a fresh Slack authorization URL. This opt-in permission
upgrade preserves the active grant and import until OAuth completes.

### Thread references (September 2026)

For a verified public community room, a non-audio Slack file share with a
caption can anchor a thread. Only the authored caption is mirrored. File
metadata, previews and download links stay out of the displayed message.
Uncaptioned non-audio files stay excluded. If the original author removes an
already mirrored caption, an explicit empty edit or an authorized history
observation replaces it with “File caption removed.” and keeps the thread.
Missing text alone never triggers a removal. Existing audio handling is unchanged.
An authorized history page uses a separate receipt key for eligible captions
so an older ignored receipt cannot strand replies. Existing deliveries, links
and deletion records continue to prevent duplicate or resurrected posts.

Slack message attachments with canonical `original_url`, `from_url`, or
`title_link` permalinks are retained as `Thread` links in both public and private
imports, including edits. Quoted bodies and quoted-author metadata are never
copied from these attachments: a private thread may be forwarded into a public
channel.

The existing authenticated `GET /api/v1/community-chat/link-preview/?url=…`
returns `thread: {channel_id, message_id}` for an available mirrored Slack
message. This is an address only. Clients fetch the original event plus its
edits/deletions with their own relay identity, use the relay's canonical channel
routing after a move, and open that thread within MLAI Chat. Private mappings
require the requesting account's live/paused mirror and non-revoked grant.
Unknown, disabled, or deleted mappings return 422 without public URL scraping.
Thread mapping responses use `Cache-Control: private, no-store`.

Older dropped references can be revisited only through the bounded member worker
when their source message remains inside its permitted history window. The
standalone thread-reference backfill is removed. Cleanup does not promise a
historical rewrite and does not alter already queued immutable edits.

## Durable synchronization rollout (14 September 2026)

Migration `integrations.0047_message_sync_reliability` adds the encrypted callback
inbox, conversation scheduling state, resumable page/thread jobs, shared provider
budgets, heartbeat records and public delivery leases/canonical requests. Apply
this migration before deploying code that reads the new columns. Enable
`MESSAGE_SYNC_ENABLED` only after all bridge worker replicas use this version.

Configure `MESSAGE_SYNC_SLACK_APP_ID`, `MESSAGE_SYNC_SLACK_APP_TOKEN` (an app-level
token with `authorizations:read`) and, when the public bot is enabled,
`MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID`. Slack event recipient expansion is
paginated and checkpointed in the encrypted inbox. Private routing occurs only
after expansion completes; another workspace's installations are excluded.

`MESSAGE_SYNC_SLACK_DISTRIBUTION` defaults to `restricted` (one history/replies
request per minute). Use `internal` or `marketplace` only after verifying that
classification with Slack. Admission and Retry-After are shared by app,
workspace and method across bot/user tokens and worker replicas. Quota updates
use a separate, short PostgreSQL transaction so a rolled-back delivery cannot
refund an upstream API request. Other bridged methods currently use a
conservative tier-2 admission interval. Privacy revocation calls remain exempt.
See [Slack rate limits](https://docs.slack.dev/apis/web-api/rate-limits/) and
[recipient authorizations](https://docs.slack.dev/reference/methods/apps.event.authorizations.list/).

The worker seeds every enabled public mapping and live owner-private
conversation in bounded batches without login. Recent-head, archive and known
thread jobs retain separate checkpoints. Each claim admits one conversation's
page; workspaces and conversations rotate by last served time. Foreground
activity does not override that rotation. Archived thread jobs remain durable
and recur after scan completion. Private pages revalidate the existing grant,
registration, membership and history-window boundaries before their writes.

Public delivery claims admit one row per conversation, with at most four sends
in parallel. The first complete public adapter request is persisted before I/O;
retry uses that immutable request. UUID leases fence stale completion/failure
writes. Private deliveries retain encrypted storage and their consent locks;
claim generations reject results from replaced workers, and quiet conversations
receive turns ahead of more work from recently served conversations.

`python manage.py message_sync_status` reports backlog age, overdue jobs,
expired leases and worker heartbeats without message bodies. A verified callback
is acknowledged only after its encrypted receipt commits; downstream failure
retains it for retry, and successful routing clears its body while retaining the
deduplication identity. Job errors contain bounded machine codes.

These source changes do not certify Slack source parity or deployed readiness.
Public absence-based deletion repair, full discovery pacing, relay ingestion
sequence replay, persistent client bootstrap and the release/soak qualification
are tracked in the cross-repository implementation plan. Operational rollback
stops admission to the new lanes and retains their tables and checkpoints;
never reverse/drop a used sync schema as a routine rollback.

### Distinct public and private Slack apps

MLAI's public bot (`A0BDH1ZG76X`) and owner OAuth app (`A0B0NDG6VL0`) are separate apps. Configure `MESSAGE_SYNC_SLACK_APP_ID` / `MESSAGE_SYNC_SLACK_APP_TOKEN` for the public bot and `MESSAGE_SYNC_SLACK_USER_APP_ID` / `MESSAGE_SYNC_SLACK_USER_APP_TOKEN` / `MESSAGE_SYNC_SLACK_USER_SIGNING_SECRET` for owner OAuth. Each app-level token needs only `authorizations:read`; these credentials belong in deployment secrets. Callback signatures bind the claimed app to its signing secret, and recipient expansion and API budgets use that same app identity. A single-app deployment can omit the user-app overrides.

Deploy callback verification with `MESSAGE_SYNC_ENABLED=false` before verifying a newly configured Slack event URL. The private app's event subscriptions were disabled during the 14 September inspection and must be enabled for live user events after URL verification. Existing users' token scopes and explicit mirror consent remain authoritative; adding a subscription does not authorize additional private access.

The Docker worker health probe runs `message_sync_status --check --local-worker`, checking fresh inbox, history, public-delivery, private-delivery and read-state heartbeats from the current container. Enabled deployments wait for these heartbeats and fail if a previous container is the only worker reporting. Status output contains queue ages, expired leases, source coverage classifications and shared provider cooldowns without message bodies or credentials. History and live delivery run in independent bounded lanes, and source-limited scans report unknown absence instead of claiming empty or deleting records.

### Selected-window publication and retired registrations (September 2026)

Owner Slack import honours the selected 7-day or 30-day window using the original
Slack message timestamp. A recent edit or a delayed callback does not turn an old
message into a newly eligible message. Recent replies may be shown without an
out-of-window parent body. Deletions still remove content previously imported.
Explicit all-history consent remains separate; legacy zero-valued grants remain
bounded. Provider pagination is rechecked before persistence, including after
restarts and changes to the consent window. Source-limited responses preserve
unknown absence: they cannot infer deletions or certify a first complete import.

`channel_catalog` includes `ready_for_display`, `history_complete`,
`slack_conversation_id`, and `history_oldest_ts` for
each device-authorized mirror. The latter is a numeric Unix-seconds string, or an
empty string for explicitly authorized all-history. `last_message_at` is source
activity, never relay arrival time. Complete publication requires a completed
selected-window scan, successful delivery of its relevant backfill, an active
current grant and a live conversation with activity inside the selected window.
An explicit open-DM action can qualify an empty conversation after its completed
empty scan, using an intent bound to the exact consent, OAuth generation and
owner device. This does not make a background-discovered empty conversation or
a conversation with actual old activity eligible. Progress counts use the same
durable scan, consent, source-limit and delivery prerequisites.
Cancelled delivery tombstones from a replaced room (`dead` with the exact
participant-change cancellation reason) do not block the new room's publication,
matching refresh progress. Genuine current-room delivery failures still do.
Clients display acknowledged partial history immediately and hide imports that
have neither an acknowledged message nor complete publication. They also filter
cached Slack bodies by the same source cutoff and use full Slack timestamps to
order messages sharing a second.

Once an import is published, a presentation cache bound to the owner, consent,
room, participant hash and selected history window preserves it during ordinary
background refreshes. A new consent or membership boundary invalidates that
qualification. The source activity/window and active grant are checked on every
response. Cache loss fails closed until the import qualifies again; it does not
make the cache an authorization source.

ID-only `ready_for_display: false` catalogue entries fence older registration
UUIDs for the verified owner, including after pause or disconnect and across old
Slack connections. These contain no historical names, participants or
bodies and confer no relay access. Clients must retain these entries as hidden
IDs, rather than counting old relay memberships as native group chats. Group/DM
classification uses Slack's conversation type and people, not device or shadow
identity counts. Missing Slack read snapshots mean unknown unread state; imports
must not fabricate unread badges while those snapshots are loading. No wholesale
Slack mark-read operation is performed by import.

Confirmed quiet conversations skip relay reprovisioning and receive a bounded
background-history cooldown; new callbacks remain independently active. Internal
and Marketplace Slack apps use 200-item history pages, while restricted apps
retain 15-item pages and their existing shared request budget. Larger pages do
not raise the number of allowed requests. Unbounded history omits `oldest`
instead of sending a zero timestamp.

Shared public channel mappings have their own community-wide archive policy and
no owner grant. The selected private-import window applies to every grant-backed
mirror, including private channels; it does not change shared public retention.

### Current-room archive proof

Complete publication requires archive `import_contract_version=2`, the current
participant hash and channel ID, and complete unrestricted source coverage.
The contract version is recorded when the archive starts. Finishing a resumed
pre-version cursor does not certify pages read under older code. The completed
old scan is followed by a fresh selected-window scan; active leases, partial
checkpoints and provider backoff are preserved.

The fair recovery turn also upgrades known recent conversations missing that
proof, at most one conversation per owner per round. Old and unknown quiet
conversations are not swept. An explicit compose action can refresh an old empty
DM that lacks proof, while preserving any active scan. A source-limited current-version attempt stays
unqualified without causing an immediate rescan loop. The presentation latch
uses a versioned namespace and retains an already qualified view only within
its exact existing owner, consent, device and participant scope.

### Progressive presentation of cached private history

The first successfully acknowledged create in the current private relay room
records a separate content-free `presentation` receipt. It binds the owner,
source, consent window, OAuth generation, room and audience. Its source timestamp
must remain inside the current consent window. `ready_for_display` accepts this
receipt while `history_complete` stays false until the full source/archive and
delivery checks succeed. An incomplete or source-limited scan therefore cannot
hide messages already delivered to the relay or claim complete Slack history.
The existing encrypted outbox and canonical relay remain the only message stores;
no additional copy of private message bodies is retained in backend metadata.

Receipt recovery also covers rooms imported before this change. A targeted open
worker asks the existing relay receipt API about at most 20 completed create IDs
per turn, holding the current grant, conversation and device authority checks.
Only a receipt acknowledged for that exact room can qualify cached content.
Unconfirmed batches advance a saved cursor; retries retain the provider due time,
and web requests never wait for relay or Slack I/O. Pre-existing `importing`
intents receive one such recovery pass before a terminal source-limit decision.
Stable-room device changes carry the frozen receipt only after the relay audience
update succeeds. Reset, disconnect, source or consent changes invalidate it.

An explicit Slack `is_limited` response with no accessible messages, or a completed
current-room source-limited scan after delivery and receipt recovery have drained,
returns `409 inventory_source_limited`. Clients show the Slack history limitation
instead of polling indefinitely or asserting that the conversation is empty.
Available cached messages still open normally. Refresh status preserves a
current-room archive limitation even when the recent head is accessible and
includes `delivery_revision`, the latest completed delivery update timestamp,
so clients can fetch new messages, edits, deletions and reactions without
restarting an archive scan on every open.

### Bounded source recovery for failed imports

The durable worker's existing state-seeding tick schedules fresh source recovery
for erased terminal backfill rows. Each round considers at most five owners and
one conversation per owner, with a durable owner turn so a busy or blocked owner
cannot monopolize the queue. Each conversation marks at most 200 rows. Current
grant, scope, consent and registration checks fence the operation. Active leases,
partial history states and between-page checkpoints are preserved; an incomplete
scan finishes before a new recovery begins. No OAuth refresh or message body I/O
runs in this scheduling step.

Scheduling keeps terminal rows terminal and erases any retained old payload. It
marks the selected rows for a fresh scan of the current consent window. Only
source observations can repopulate their bodies through the normal guarded
history writer. After a complete unrestricted scan, remaining absent rows become
superseded tombstones; a source-limited scan leaves them unqualified. Already
scheduled or superseded rows do not continually restart recovery. Rows that have
aged outside consent are recorded as excluded without a provider request.

One explicit compatibility exception addresses private `reaction_add` failures
from the retired seven-emoji adapter allowlist. The successful production rollout
of [chat PR #145](https://github.com/MLAI-AUS-Inc/mlai-chat/actions/runs/34502746861)
completed on 10 September 2026 at 16:52:06 UTC. Recovery requires an exact adapter
HTTP 400 failure before that bound, a standard Unicode reaction accepted by the
current pinned emoji data but rejected by the old allowlist, an in-window source
target, the current participant boundary and a verified registered owner device.
An existing legacy `history_recovery_scheduled` flag can acquire this audited
exception once; staged exceptions remain excluded from repeated scheduling.

The exception preserves the original failure time and fixed error code. The
reaction remains DEAD, permanently fenced and body-free while a fresh archive
records its source metadata. Only completion of that exact unrestricted archive
can reconstruct and release the reaction, or supersede it after qualified
absence. Other scan epochs, source-limited pages, revoked devices, later HTTP 400
errors and all nonmatching permanent failures remain fenced.

A separate diagnosed exception handles a permanently rejected reply whose
completed parent mapping belongs to a retired participant boundary. Target and
outbound-echo lookups require the current boundary; observing an old completed
message in Slack rebuilds its mapping without relabeling the old destination.
Before that replacement, affected failed children retain a content-free audit
of the old parent mapping. Only the exact HTTP 400 / stale-parent condition,
current owner device, registration, consent and selected source window authorize
recovery; ordinary create failures remain fenced. Previously live failures are
included in this narrowly diagnosed repair.

The old failed body is erased first. A new archive may stage a freshly fetched
reply while it remains DEAD and permanently fenced. An unrestricted complete
scan qualifies the reply; normal dependency handling waits for the current
parent and only flattens when that parent cannot progress. Limited coverage
erases staging. A source-body hash prevents retention cleanup from releasing an
empty replacement; a later fresh source observation can recover it. Scalar and
batch delivery keep the existing backend delivery ID: the adapter rebuilds the
signed event with its current channel/audience and deduplicates by event ID, so
a new room cannot reuse an old accepted receipt. Older outbound rows without any
recorded boundary are not relabeled: fresh Slack import may duplicate an old
native root in the same room, because its original destination cannot be proven
from the retained metadata alone.

This path needs no database migration or manual dead-row requeue. Recovery waits
for the existing provider budgets and fair scheduling; a cooldown expiry is not
an import-completion deadline. `integrations.tests_message_sync_recovery` runs in
the durable PostgreSQL CI gate, alongside
`integrations.tests_slack_private_target_boundaries`.

Head and thread repair use the same author admission rules as archive import.
An owner IM does not admit an unrepresented Slackbot author merely because a
history response contains it. Previously queued backfill operations for that
exact system author become content-free superseded records when no registered
source identity can represent them. They do not add recipients or shadow
identities. Human replies can then use the existing unavailable-parent fallback
instead of retrying forever. Unknown human authors retain their failure fence;
group history with an already registered import identity continues to preserve
bot and departed-member attribution.


### Focused Unreads section (September 2026)

Read snapshots expose `has_personal_mention` separately from the existing numeric
badge. It is true only for an unread source post containing the owner's exact
Slack mention entity (`<@USER>` or `<@USER|label>`). Broadcasts such as `@here`,
`@channel`, self posts and already-read posts do not qualify. A truncated page
with no observed personal mention returns null, not a claim that none exists.
A confirmed read covering the latest message clears this flag; a partial read
leaves it unknown pending reconciliation. The flag participates in snapshot
invalidation, so it reaches all devices through the existing owner-scoped feed.
Clients collect unread IMs/MPIMs and personally mentioned channels into Unreads;
ordinary channel activity stays in the regular channel sections.

A client may project a pending read over its retained source snapshot for
immediate feedback. It must retain and retry the intent, never hide messages
newer than the requested source timestamp, restore source state on rejection,
and accept a later deliberate Slack mark-unread after confirmation. This
presentation projection does not alter the authoritative server snapshot.


Slack file preview reads preserve temporary scheduler/provider deferrals as HTTP
503 `preview_pending`, with `Retry-After` and `retry_after_seconds`; they are
`private, no-store`. Clients retry bounded short waits without asking users to
reconnect Slack. Permission/unsupported-file failures remain 422. Both bot and
owner `files.info` reads use the shared app/workspace/method budget (Tier 4,
0.6 seconds between admissions); actual Slack 429 cooldowns take precedence.
Metadata and image caches remain authorization-scoped. Slack-provided PDF/video
thumbnails can use the image proxy; original document/video playback remains in
Slack when no supported preview is provided. Non-image files without thumbnails
produce a usable link card, not a metadata exception.

Failed public-link metadata and image fetches are suppressed for 60 seconds,
then retried on demand. Slack network timeouts use a 15-second shared cooldown;
provider deferrals retain their reported retry delay, with cached failure state
expiring within 60 seconds. Local scheduler admission waits are not negative
cached. Only failure state is cached, never raw exceptions or provider bodies.
Private Slack cache scopes include the owner, workspace, grant, consent time
and connection, and every image request still checks current authorization
before using either a successful or failed cached result.

Successful Slack-file HTTP responses are also `private, no-store`: clients and
servers already cache by account/authorization scope, while a browser HTTP cache
cannot represent a subsequent account's conversation access. Browser and Tauri
CORS expose `Retry-After` without expanding credentialed origins.


### Workspace mentions and reaction preflight (2026-09-21)

`GET /community-chat/slack/users/` accepts `channel_id` for mention searches.
This mode includes active workspace people and apps, with `is_member` (`null`
while membership is loading), verified `profile_id`/`pubkey` bindings, a resumable
`next_cursor`, `membership_pending`, and `retry_after_seconds`. It never returns
email addresses. Mention rows also include display name, real name, username,
avatar, and `is_bot` when known. The device-scoped
`GET /community-chat/slack/?channel_id=<MLAI channel UUID>` includes the
mirror's saved `participants`, allowing the composer to rank private-channel
members before the wider workspace search completes. Unbridged native channel searches set `native_only`; invitations
there use the verified native key and require an existing MLAI Chat account.
Unlinked identities are resolved with one batched query per page; linked accounts
still resolve against current device bindings. Active private-channel search pages
are cached per grant/consent/OAuth generation and revalidated against current
authority before returning. Clients must follow
continuation cursors even when a page contains no matches.

Mention searches do not require a private-message import grant. Approved community
members can search the configured community bot's workspace directory when imports
are paused, disconnected or absent. The bot's `auth.test` workspace must match
`MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID`; its credential needs `users:read`. These
public metadata caches are partitioned by workspace and installation credential.
The bridge worker warms one `users.list` page per turn into a shared sanitized
workspace snapshot, then refreshes the complete directory every 15 minutes.
Until the final page is available, searches continue to use the existing
resumable page cache. Completed snapshots let a name query search the whole
workspace immediately; response pages remain limited to 50 people and cursors
stay bound to a snapshot through refresh. A prior complete snapshot remains
available while a refresh is in progress. Private-channel searches can use
that same public-name snapshot only in the configured workspace and still
validate the owner's live grant and derive membership from the owner's channel.
Private Slack membership still uses only the owner's live grant. A paused private
channel or an inaccessible public membership list reports unknown membership,
never a fabricated empty member list. The configured Public Roo target is returned
on an initial matching search even when directory reads are temporarily deferred.
The bot token is never used to read private messages or invite people. DM directory
requests without `channel_id`, invitations and DM creation retain their existing
owner-consent requirements.

Directory queries also match an exact Slack user ID and return `workspace_id`.
Clients use this existing authenticated read to display imported references to
people outside the channel. They verify the source workspace and exact user ID,
retain literal code/examples, and convert `<!channel>`, `<!here>` and
`<!everyone>` to callout chips. This display recovery applies to existing stored
messages without reposting, inviting anyone, or adding notification recipients.
Private deliveries also convert callouts independently of participant profiles.

DM directory reads without `channel_id` also reuse the warmed workspace snapshot
and its versioned pagination. If no snapshot exists, owner-scoped sanitized pages
are shared between name searches for ten minutes. Owner consent is checked before
reading cached people and again before returning. DM pages omit the owner and
bots, and expose optional `pubkey` and `profile_id` from the existing verified
identity resolver. Links are resolved live on every page, never stored with the
cached names or inferred from matching names. Clients can combine native and
Slack directories using this verified key and choose an available common
transport for the recipients. A native-only person and an unlinked Slack-only
person still have no common private conversation transport.

Explicit `slack-mention` tags preserve selected Slack IDs through public and
owner-private deliveries. The worker validates workspace identities and excludes
code spans when converting labels to Slack mention syntax. Non-members may be
referenced; a mention itself does not invite them or grant channel access.

### Instant mention list (2026-12-07)

`GET /community-chat/mentions/directory/` returns the whole community people
list for on-device @ search: `{workspace_id, version, users}`, each user with
`slack_user_id`, `display_name`, `real_name`, `username`, `avatar_url`,
`is_bot`, and verified `pubkey`/`profile_id` when linked. It is built from the
cached workspace snapshot and makes no Slack call. It carries no channel
membership. `?version=<v>` answers `{workspace_id, version, unchanged: true}`
when the client already holds that list. Before the first snapshot it answers
an empty list with `retry_after_seconds`.

Every user row has `kind`: `human`, or `agent` with `agent_kind: "slack_bot"`
for Slack apps. With `AGENT_RUNTIME_MENTION_DIRECTORY_AGENTS` on, the answer
also has `agents`: MLAI Chat agents members can tag, each with `pubkey`,
`display_name`, `handle`, `avatar_url`, `kind: "agent"`, `agent_kind`
(`personal_dot` or `community_agent`), `owner_name`, `owner_pubkeys` (the
owner's verified devices) and `guest_reply`, which says what happens when
someone other than the owner tags it: `owner_only` (a short fixed reply),
`silent` (no reply) or `public_reply` (answers in a public thread). Community
agents also list `channel_ids`. `version` covers both lists. The agent list is
the same for every member, cached for five minutes and cleared whenever an
agent or its grant changes.

`POST /community-chat/slack/users/membership/` with `channel_id` and one to 50
`slack_user_ids` answers `{members: {id: true|false|null}, native_only,
membership_pending}`. Without `slack_user_ids` it also answers `member_ids`,
the channel's whole Slack member id list (`null` when unknown). `null` means
membership cannot be proven now.

The channel-scoped search reuses its live "channel is still public and joined"
proof for 60 seconds per reader and channel, and never once the bridge row
records the channel as private or archived.

After a successful send, the clients show a local, private invitation card.
`POST /community-chat/slack/users/` accepts `channel_id` and `slack_user_ids` only
after the user chooses to invite. It uses the owner's Slack token and Slack's
role/scope checks. DMs require a new group conversation instead of exposing the
existing DM's history. Native invitations remain relay membership events.

`GET /community-chat/account/ai-consent/?reaction_target=<event-id>` adds
`reaction_requires_consent` so clients can explain public Slack sharing before
publishing a reaction. It returns no message content. The delivery-time consent
check remains authoritative; permission failures are terminal, not transient
provider failures. Connection retries reuse the original signed event ID.

Preview clients cap concurrent downloads and retain loading state through bounded
provider backoff. The backend coalesces concurrent metadata reads for the same
Slack file, while each request still checks current account/channel authority.

## Rich display content and Roo topic actions (September 2026)

Both public and private/history import paths now prefer visible Slack `blocks`
over notification fallback text, converting headers, sections, fields, context,
rich text and labelled links to the clients' Markdown dialect. Public canonical
metadata retains converted display Markdown for deferred mention resolution,
not the raw interactive block objects/values. Private display text stays in the
existing encrypted queue. Code contents are preserved. Creates and edits share
the same conversion.

Roo topic-choice, cancel and delivery-mode buttons carry source references and a
content/action digest as ordinary Slack URLs. The account-authenticated
`GET /api/v1/community-chat/slack/message/` reads the current card; `POST` requests
one explicitly chosen action. Neither accepts a caller-supplied Slack actor or
action value. The active owner grant and a live private mirror/enabled public
mapping are required. Consent is revalidated under its existing lock before the
Roo call. Ambiguous mutation timeouts retain a short message lock.

The configured Public Roo service exposes `/api/chat-actions`, using the existing
internal mention service credential. It fetches the current bot-owned Slack
message, validates the digest/DM counterpart, and invokes the existing Slack
handler, including requester/delegation checks. Deploy Roo first, then backend
web and bridge workers, then clients. No migration is required. Existing cards
can be refreshed on demand; no historical rewrite is performed by this change.

### Targeted read probe selection (disabled by default)

`MESSAGE_SYNC_TARGETED_READ_POLLING=false` preserves legacy selection. When
explicitly enabled, the worker selects visible/own-message hints first, source
activity beyond the last observed `last_read` after 30 seconds, then known
unread rechecks after 60 seconds. Every third turn reserves capacity for the
oldest eligible possibly-unread or known-unread conversation, so continuous
visible hints and cache repairs cannot starve existing unread risk. The safety
reservation takes precedence when the two reservations coincide. Unknown
baseline observations and observations
older than `READ_STATE_SAFETY_SWEEP_HOURS` (default 6) receive every tenth turn
and all spare capacity. Oldest-first selection and source-ID continuation keep
safety work from starving. Per-target Retry-After deadlines and shared provider
admission still apply to every tier. Source activity only selects work; it never
asserts an unread count. Mirrored history count probes retain their separate
future adoption gate, so scheduling can be rolled out before relay unread.

Operators can scope `refresh_read_state_once(owner_id=<positive integer>)` to
one approved test owner. This narrows normal lease selection; it preserves due
times, consent, current grants, provider admission and retry deadlines. Omitting
the argument retains global worker scheduling. A scoped canary is not evidence
of population-wide freshness or a latency percentile.

Owner posts receive an `own_message` probe hint only for explicitly authorized
Slack recipients whose current grant user matches the event author. Bot, edit
and deletion callbacks do not receive owner priority. The hint is metadata only,
never a read assertion. Dirty generations survive provider budget pauses and
are cleared only by the matching successful observation. Activity renewals do
not downgrade an existing visible or owner hint.

### Targeted read coverage

With targeted polling enabled, `complete` requires completed discovery, no
pending eligible channels, and a baseline observation for every eligible
conversation (including explicit source exclusions). `fresh` requires complete
coverage and observations within 120 seconds for possibly unread or known unread
conversations. Quiet read conversations may remain fresh between six-hour
safety sweeps; archive completion and cache occupancy cannot prove coverage.
The response includes `freshness_basis=possibly_unread` and a content-free
`possibly_unread_channels` count. Disabling the flag restores the legacy rule
that all observations must be at most 120 seconds old.

### Account inbox read exports (default off)

`MESSAGE_SYNC_INBOX_READ_EXPORT=false` gates HMAC `read_cursor` callbacks before
any database or Slack operation. The exact payload contains `type`, tenant
`community_id`, opaque `account_key`, `channel_id`, `op`, `read_through_event`,
`read_through_us`, and `revision`; frontier and revision are decimal strings.
The tenant must match membership adapter capabilities, and the account HMAC must
match a mapped room's owner. User/grant/connection locks serialize revision
deduplication with current consent and verified-device authority.

Inbound messages resolve their Slack identity from delivery links; native posts
resolve their confirmed destination. Otherwise the latest inbound timestamp at
or before the display frontier is used. When an outgoing native create is still
pending, the backend commits a per-room `waiting_anchor` entry before returning
`queued`. The relay can then deliver other rooms without waiting for that link.
Storage or adapter failures still require callback retry. The waiting entry
keeps its original revision, request time and applied fence. It is separate
from resolved `pending` rows so older workers can safely ignore it during a
rolling upgrade.

The owner worker retries a missing link after 30 seconds on its normal turns.
It checks the original account, consent, OAuth generation, device verification,
room, private audience and write scope before each attempt. A deferred write
requires the exact native Slack destination and never falls back to history.
The waiting entry itself serves as the durable receipt. A newer relay revision
replaces it, and a direct owner mark-unread cancels the same waiting read
whether addressed by Slack ID or Chat room ID. With cursor push enabled,
deferred reads and unreads recover the prior consent revision before writing
to Slack. An unavailable Slack read position backs off only the affected room.
Private lookups stay in the current owner audience and never use public message
tables.

The existing durable read receipt handles ordinary advance-only exports. An
explicit unread cancels older read intents and uses the exact anchor position
through the same consent/device/provider admission checks. Connection JSON
coalesces by newest relay revision. Only provider confirmation or permanent
settlement advances `applied`; temporary failures retain pending work and the
provider retry deadline. Missing write scope, revoked access, cancelled reads,
and seven-day expiry release the causal fence. Disconnect erases pending source
IDs/timestamps while retaining only native room/revision fences.

Unknown/unmapped account callbacks are harmless no-ops. Before the first source
probe in a consent generation, the backend obtains a signed private relay
frontier for exports recorded before the current consent, plus device revisions
that have no export because the room was not yet bridged. These are permanent
give-ups, not pending writes under current consent. Recovering them into the
connection JSON prevents an initial probe from being fenced forever. Exports
recorded during current consent retain their confirmation fence.

### Account inbox source observations (default off)

`MESSAGE_SYNC_INBOX_CURSOR_PUSH=false` gates source observations. The backend
captures `applied_revision` before `conversations.info`, preserves that fence in
metadata checkpoints, and queues the returned exact `last_read` before any
history-count request. A history quota pause therefore does not delay cursor
push. Source-only inventory rows retain their existing snapshot path.

Connection JSON coalesces each mapped room to its newest observation. Source
revisions increase across clock reversals and survive disconnect without Slack
identifiers. The dedicated source outbox is removed on disconnect. Confirmed
reads/unreads queue an observation after export settlement; temporary provider
failures cannot open the fence. `regress` requires an observed backwards cursor
and remains meaningful against the last delivered cursor when intermediate
transport work is coalesced. A causal-fence/unknown-account acknowledgement
schedules a fresh probe and does not record the observation as applied.

Transport retries retain the original timestamp, source revision and payload.
After 90 seconds the outbox requests a fresh metadata probe instead of making
stale data appear fresh. Current consent, scopes, mapped room, OAuth generation
and verified-device routing are checked before each push. Mirror publication
wakes a fresh initial probe after commit; existing mirrored rooms without a
source baseline participate in reserved safety capacity and spare turns without
displacing hot-room probes. Legacy kind 20003 notifications remain enabled.

These drafts remain disabled pending controlled Slack acceptance and the
three-day shadow comparison. No backend migration is introduced.


### Verified bridged mentions (default off)

`MESSAGE_SYNC_INBOX_MENTIONS=false` preserves the existing delivery envelope.
When enabled, explicit Slack user mentions resolve only through active account
identity links and current verified devices. Unknown users, legacy key-only
links, names, emails and broadcast keywords do not become native mentions.
The optional `mention_pubkeys` field is sorted, deduplicated and bounded to 200;
private deliveries select a verified device inside the registered audience.
Empty optional fields are omitted for older adapter compatibility.

Public outboxes freeze mention keys in the canonical signed-delivery envelope.
Private outboxes freeze them when first queued and preserve them across retries
and identity changes. Older pending deliveries retain their original empty
mention set; a transition to another registered audience creates a new room's
set. Frozen private broadcast reply metadata also preserves the existing relay
main-timeline marker, so those replies qualify for the unread projection.
Rollbacks stop adding metadata to new deliveries; already frozen deliveries
retain their deterministic event identity. Disabling the adapter inbox flag
pauses deliveries containing this metadata rather than stripping tags.

The adapter emits `bridge-mention` tags without adding native `p` recipients.
The relay timeline accepts these tags only from registered trusted bridge
signers. This contract does not create duplicate native push notifications.
Old signed events without mention tags cannot acquire them retrospectively;
shadow comparison must distinguish that historical coverage limitation.

### Relay-owned counts for mapped rooms (disabled by default)

`MESSAGE_SYNC_RELAY_READ_COUNTS=false` preserves current history probes. Enable
it only after supported clients use relay inbox counts. It additionally requires
a current source-cursor capability context for that exact owner, source and mapped
relay room. Missing capability or recovery context retains the legacy probe.

Mapped private conversations and public bridge channels then need only
`conversations.info` for `last_read`; their source observation still captures its
causal fence before the provider request. Snapshot metadata uses
`count_source: "relay"`, with unknown numeric and personal-mention counts instead
of fabricated zeroes. `is_unread` is a scheduling hint from known source activity,
not the count authority. The relay supplies all room counts and mention truth.

Source-only owner-directory rows keep their existing history and numeric count
behavior, even though they are also represented as read-target conversations.
Provider admission, Retry-After handling, export shares and safety-sweep quotas
remain unchanged. Rolling back the flag restores history probing without deleting
cursors or source observations.


### Slack open scheduling and diagnostics

`MESSAGE_SYNC_OPEN_PRIORITY_ENABLED` defaults to `true` and can restore the
previous scheduling preference when disabled. Pending owner opens receive three
of every four discovery turns, preserve FIFO during provider delays and return
unused admission turns. The two import slots may prefer an opened private room
across members until its first presentation/publication proof. Its first archive
page and pending private message delivery receive priority, bounded by the
five-minute foreground marker. Shared method admission, consent-selected history
and current-device/audience checks are unchanged.

Provisioning, first presentation and ready responses emit content-free
`slack_open_provisioned`, `slack_open_presented` and `slack_open_ready` logs with
only grant/request IDs and latency. Aggregate minute/hour counters and discovery
heartbeat/open queue health appear in `message_sync_status`. Discovery is not yet
a required `--check` lane: activate that separately after a production heartbeat
exists.

Optional unread source prefetch defaults off, with six rooms per member per hour.
It follows explicit opens and device recovery, validates eligible cached unread
sources against Slack, and uses all verified owner devices at normal import
priority. Its flags/cursor contain no message bodies; privacy and metadata
consent fences remain unchanged. Enable it only after open-priority measurements.

### Private refresh completion and skipped work

Private refresh responses retain `status` in `syncing`, `complete`, or `error`.
`failed_messages` counts retryable failed rows only; `queued_messages` excludes
queued rows with three or more attempts. Those keep retrying in the background
and appear in `stalled_messages`. Additive fields `skipped_messages`,
`undeliverable_messages`, `stalled`, `partial`, and `retryable` distinguish
terminal skips and stalled work from errors that Retry can repair.

Unrepresented authors get one membership refresh, proven by a per-conversation
confirmation newer than the request, before a content-free tombstone is written.
Missing participant identities (`identity_stale`) never become tombstones.
Narrowing group-history consent sweeps excluded queued authors. A fresh source
observation that resolves under the current participant hash re-admits the row.

### Slack open progress and directory budgets

GET `/slack/users/` has its own per-account `community_chat_slack_directory`
bucket (default 120/minute). A 429 returns
`{"error":"slack_directory_rate_limited","retry_after_seconds":N}` with
`Retry-After: N`. POST invitations retain the home bucket.

Open 202 responses add `stage`, `attempts`, `request_id`, `requested_at`,
`deadline_at`, approximate `queue_position`, and `device_access`. Stages are
queued, adding_device, validating, provisioning, and importing_history. A
never-started pending intent can report `409 {"error":"open_timed_out"}` once
in the 120 seconds following its deadline; Retry creates a new request.
Foreground polling prioritizes due queued sources without interrupting a source
whose validation or provisioning checkpoint is already in progress.

Content-free inventory rows add `device_access` (none/member/pending),
`avatar_url`, MPIM `participants` (at most eight, excluding the owner), and IM
`counterpart_has_mlai_account`. Avatars accept HTTPS only from
`avatars.slack-edge.com` or `secure.gravatar.com`. These fields use cached
metadata and verified identity links; listing them makes no provider request.

### Missing public dependency verdicts

`COMMUNITY_BRIDGE_DEPENDENCY_VERDICTS_ENABLED` defaults false. When enabled,
missing dependencies wait while work is in flight or evidence is too recent.
Positive scoped evidence can complete mutations as no-ops, dead-letter replies,
or park replies outside the import window before later dead-lettering. Ignored
bridge echoes never prove a parent absent. Discord remains on the wait policy.
Reply flattening is available only through the explicitly confirmed operator
command, limited to unfrozen Slack-to-Buzz replies. Public reaction parity
requires the adapter's reaction-catalog release. Adapter failures preserve the
legacy error prefix and may append a content-free ` [code]` reason suffix.

### Device audience fan-out

`MESSAGE_SYNC_DEVICE_FANOUT_BATCH=0` preserves existing recovery. After relay
permission scoping, stable rooms, security sign-off, and bridge-room adoption
are verified, an operator may enable a batch up to 50 (recommended 10), capped
at 20 repaired rooms per minute per owner. IM membership is immutable, so these
device-only repairs preserve the room and history without Slack I/O. MPIMs and
private channels continue through source validation.

Status adds `device_audience: {pending, total}` when stable rooms and an active
verified key are available. Pending is non-zero only for the current enrollment
target and excludes cooling or unconsented sources. Other devices see zero
pending. Only currently verified, non-revoked owner devices enter audiences;
registration cleanup and consent checks remain mandatory under lock.

Device retirement also sends preserved IM rooms through device-only fan-out.
A provisioning room must retain its room id and completed history marker to
qualify. It is repaired even when the surviving target key was already listed,
and can recover without an enrollment hint. Both modes share the configured
batch and per-minute cap. First-time provisioning and source-mutable private
channels continue through normal discovery and source validation.
