# Talk to Roo through the private Slack mirror

When no native Roo public key is configured, Community Home advertises the
first-party Public Roo Slack identity. The app explains what Roo can help with,
then opens the member's private Slack conversation with Roo using the existing
`POST /api/v1/community-chat/slack/dms/` contract. Members without an active grant
first connect Slack through the existing owner consent and OAuth flow.

This reuses Slack's one-to-one conversation ID and the owner's existing private
mirror. Opening it does not post a greeting or book anything. Messages the member
chooses to send are delivered using their own Slack authorization. Roo processes
them through its existing Slack DM handler, and its replies return through the
private mirror's live-event/history pipeline. No new agent creation endpoint,
native Roo identity or assistant deployment is required for this path.

## Configuration and boundary

- `COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID` defaults to `T05N9C1QSJC` (MLAI).
- `COMMUNITY_CHAT_ROO_SLACK_USER_ID` defaults to `U090FV0GTT4` (Public Roo).
- Either value can be blanked to disable the fallback. It is advertised only
  when `COMMUNITY_CHAT_RELAY_URL` has the canonical `chat.mlai.au` hostname.
- These public identifiers were verified against the connected MLAI Slack
  workspace and Roo bot profile on 8 September 2026. Names never select a bot.
- Opening a bot DM requires exactly one recipient and a fresh Slack `users.info`
  profile matching the configured workspace and active bot identity. The regular
  member directory remains human-only; other bots and bot group chats are rejected.
- Existing grant authorization, authenticated device binding, Slack conversation
  membership validation, private relay delivery, encryption, retries and
  owner-controlled disconnect apply unchanged.
- Bot messages remain filtered except for this exact Roo author in a Slack `D…`
  conversation or an authorized private channel (below). DM history additionally
  requires the exact owner/Roo participant set.
  Live event routing still checks each owner grant and source participant before
  enqueueing, and handles Roo edits/deletions through the same delivery ledger.

Connecting Slack does not make the member's other private conversations available
to Roo or to community analytics. This deliberate conversation with Roo is itself
an AI conversation; the app explains that messages sent there are shared with Roo
in Slack. The generic mirror privacy flag `included_in_roo=false` continues to
mean that imported conversations are not added to Roo's context or analytics.

## Verified Chat message routing

Slack may attach `bot_id` and `app_id` to a message sent with the owner's user
authorization. Public Roo verifies these DMs through the Roo-key-only
`GET /api/v1/integrations/bridge/roo/dm-actor` endpoint, independently of the
public channel actor endpoint. The scope is the exact workspace, Slack DM,
message timestamp, thread timestamp and observed owner Slack ID.

New completed Chat-to-Roo creates retain a SHA-256 digest of the acknowledged
Slack text plus the connection, OAuth, consent and Chat-channel generations in
existing delivery metadata. No private body is retained for this handoff. The
resolver requires a live one-to-one owner/Roo conversation, current connection,
AI consent, original verified device and canonical account. Edits, deletions,
revocation and generation changes invalidate the handoff. Roo compares the
signed event body to the digest before running the usual permission-checked
skills, with the source Chat event as its stable award/reply operation ID.

A callback racing an uncommitted create returns retryable 409. Unrelated bots
and old records without a receipt receive no authority. Deploy the backend
before Roo; verification applies to new messages and does not replay previously
ignored commands. No database migration or feature-flag change is required.

Run `python scripts/test_without_database.py integrations.tests_private_roo_actor`
for offline authorization and contract checks without database construction.

## Rollout and verification

Ship backend and client changes together after the normal release approval. An
explicit deployment override takes precedence over the defaults above. Verify
that the existing Slack mirror worker, user scopes and Slack event subscriptions
are operational, then test with an authorized member: open Roo twice (same private
chat), send a harmless question, receive its reply, and see the same exchange in
Slack. This live exchange requires explicit testing authorization.

Local regression tests use synthetic members and mock Slack/relay transports.
They cover native/Slack selection, disconnected authorization, private destination
validation, verified bot selection, history membership, Roo live replies, edits
and deletions, and rejection of other bots/workspaces/group channels.

## Mention Roo in an existing private channel

The owner-scoped `channel_catalog` optionally contains `mention_targets` for a
private channel whose current membership includes both the owner and configured
Public Roo. Each target has `slack_user_id`, `display_name`, `avatar_url`, and
`is_bot: true`. Names and avatars are presentation; only the configured Slack ID
can select Roo. No target is exposed for another workspace, an archived channel,
a public channel, an MPIM, or a channel the owner cannot access.

Desktop, browser and mobile show this target as **Roo · APP** in autocomplete.
Selecting it persists a `slack-mention` tag with the exact Slack ID and visible
label through drafts and signed message submission. It does not create a native
agent, add a relay participant, or send native agent notification tags. Merely
typing ordinary text `@Roo` without selecting the suggestion does not activate it.

The existing authenticated private bridge callback retains signed tags. The
backend converts selected labels outside Markdown code into Slack `<@USER_ID>`
syntax. Before posting a queued mention with the owner's existing OAuth token,
it freshly verifies channel privacy, owner/Roo membership, and the active Roo bot
profile. Revoked membership, archived/shared channels, or changed bot identity
block delivery. Existing root/thread mappings, echo suppression, retries and
revocation locks still apply. Incoming Roo creates/edits/deletes in private
channels are staged until membership refresh before owner-only mirror delivery.
No new migrations, API endpoints, OAuth grants or Roo deployment are required.

For a linked member with private-channel consent, open `master-app`, type `@Roo`,
select the **APP** suggestion, and send. Roo handles the actual Slack app mention
and its thread response returns to the app. This uses the already-invited Slack
Roo; it does not grant Roo access to any additional conversations.

Synthetic regression coverage lives in
`community_chat.tests.test_roo_channel_mentions` alongside the existing DM and
private-channel import tests. Production read-only checks can verify the target
catalog and Slack membership without posting a message. Live conversational
verification follows the explicit testing authorization rule above.

## Invoking Public Roo inside a member DM

The composer sends an explicit Public Roo selection to
`POST /api/v1/community-chat/roo/command/` using the member's Chat account
session. Its JSON body has three fields, `text`, `tags` and `request_id`.
Only the current draft and its selected identities are shared. The response
contains a private `message` for the requesting composer. The API accepts
no room, history, parent, attachments or actor fields and performs no membership
changes. The member's current device, linked Slack identity and AI consent
are checked before dispatch. Existing Roo skill permissions apply.

Deploy Public Roo's internal `/api/chat-command` first. The backend and Roo
share a dedicated `ROO_PRIVATE_COMMAND_API_KEY` deployment secret for this
route. Configure `ROO_SERVICE_URL` to reach Roo over the private network.
The existing coworking endpoint retains its separate mention credential.
Once the downstream command endpoint has been verified, set
`COMMUNITY_CHAT_ROO_PRIVATE_COMMANDS_ENABLED=true` in the backend repository
variables and deploy. This enables the member endpoint and advertises
`roo_private_commands` in Community Home. Its default is false.
The same flow works in native and mirrored DMs. A retry from the same draft
uses its original request ID. After an uncertain result, check the action's
outcome before creating a new command.
