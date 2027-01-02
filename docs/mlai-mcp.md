# MLAI remote MCP

The unified `https://api.mlai.au/mcp/mlai` resource offers private Pulse and article
drafts to ChatGPT and Codex. Current MLAI admins and committee members can also
opt into the [Socials calendar](#committee-scheduling) on the same connection.
The dedicated calendar endpoint remains available. Other clients can request
more capabilities. Each platform reviews and publishes its own listing. A built
package or merged implementation does not establish store approval or a live
release. Store packages and reviewer instructions live in `mlai-chat/tools/mlai-plugin`.

## Compatibility and consent

`/mcp/valley`, its protected-resource metadata, public OAuth client registrations,
existing token prefixes and cache keys remain compatible. Valley's only scopes
remain `startup:brief:read` and `startup:draft:write`. Its tokens cannot authenticate
at `/mcp/mlai`, and refresh cannot change audience or permissions. Existing
connections never gain Article, Community or Socials authority through an upgrade.

For clients outside the OpenAI directory profile, personal Dot permissions
are an additional explicit opt-in on this same connection. They begin unchecked, require a signed owned installation, and do
not expand earlier grants or refresh tokens. See [Personal Dot on MLAI MCP](mlai-mcp-native-dot.md)
for invocation-bound events, replies and disabled-by-default rollout.

The unified resource uses the same public PKCE S256 authorization server and
rotating refresh family, with an explicit resource indicator on authorization
and token exchange. A new consent requires a nonempty, explicit `scopes` list
that is a subset of the host's requested permissions. An absent OAuth `scope`
allows the new capability catalogue to be offered on the consent screen, because
Claude/Cursor native configurations do not document a requested-scope field.
For general clients, Chat groups both requested Pulse scopes into one choice.
The anonymous MLAI challenge advertises the shared scope set before the client
is known. Valley only advertises its original Pulse scopes. After registration,
the server intersects the client's request with the applicable policy. Explicit
consent can only narrow it further. OAuth resumes at `/connections/mcp`.
Article and Pulse grants bind one startup. Socials and Community can each be granted without a startup.

## OpenAI directory permissions

The registered redirect must match exactly. For the unified resource, callbacks
on `chatgpt.com`, `chat.openai.com` and `platform.openai.com` select the restricted
profile, including clients with generic display names. ChatGPT, OpenAI or Codex
in the registered client name also selects it for native callbacks. Names can
only narrow the offer. Persist `privateDraftsOnly` from intent to grant and
honour it across refresh. Never use an HTTP User-Agent to give a client access.

For private drafts, an approved member chooses one eligible startup and opts
into individual permissions. Article access also requires the owning founder.
These four permissions still give a maximum of eight draft tools. The fifth
permission is optional and works independently of startup access.

| Required permissions | Tools |
| --- | --- |
| Either read permission | `list_startups` returns the selected startup only |
| `startup:brief:read` | `get_startup_account` returns source readiness only, plus `get_monthly_update_brief` and `get_draft_status` |
| `startup:brief:read` and `startup:draft:write` | `save_narrative_draft` |
| `article:read` | `list_articles`, `get_article_draft` |
| `article:read` and `article:draft:write` | `revise_article_draft` |
| `socials:schedule` with selected accounts and a current MLAI appointment | `get_social_calendar`, `schedule_social_post` plus the [campaign tools](#campaign-approval) on fresh live grants |

The server sets `directorySocials` on a new directory intent when the request
includes Socials and on the grant only after explicit account consent. The
`privateDraftsOnly` marker continues to restrict all startup permissions.
Refresh cannot add Socials. Losing a qualifying role hides all calendar tools
and blocks direct calls. A mixed grant retains its independently authorised
draft tools while the underlying device session remains valid. A guessed tool
name cannot prompt a non-publisher to escalate their permissions.

Community, Dot, events, startup publication, article publication, generation
and purchases remain unavailable. Check the current revision before changing
private text. New article
edits require a successful worker review read. Refuse uneditable fields and
stale, deleted, approved or published drafts. A changed article can have a
pending preview. Read the saved text back before claiming it is visible.
When a completed, copy-only draft has verified saved Markdown and only its
visual preview is pending, private edits use the direct text editor. It
accepts up to 20 fields and 100,000 replacement characters in one atomic
batch. The service checks the original text and the worker checks the exact
revision under lock. A busy worker can still reject the save. Do not split
or retry a rejected batch without checking the current draft.

The directory connection returns an article text view. Inline Markdown images
become descriptions. Private storage paths and signed download links are
withheld from titles, Markdown and editable fields. Edit a field containing
private media in MLAI Chat. The connector never uses substituted text as the
original value for a write. This filter runs before both MCP response formats
are generated. It leaves the founder's canonical export intact.

For completed copy-ready articles, both private draft reads and edits return
the signed-in MLAI Chat draft page as `reviewUrl`. It waits for startup settings
on first load and can show saved text while the preview rebuilds. The URL only
identifies the run and startup. Other article types retain their review page.

A completed, copy-ready article can have a `WrittenArticle` record created at
packaging time. The private connector requires a single exact source match,
verified portable delivery, `written` status and no evidence of approval,
handoff, publication, a posted link or a conflicting article. The worker must
still return a current editable draft. The general dashboard keeps its own
article grouping.

**Compatibility.** Older mixed OpenAI grants require reconnection for private
draft permissions. Existing agent-only grants with both server-side native
bindings, no startup and no profile marker keep their prior authority subject
to all existing native ownership, expiry and revocation checks. Fresh OpenAI
consent cannot create a native grant. New native connections will need a
separate reviewed registration. A new display name alone is insufficient.
The separate ChatGPT Dot bridge and existing Valley grants are unaffected.

Release compatible consent clients first. Verify the real ChatGPT and Codex
registrations, including any loopback client, resolve to this restricted
profile before submitting. An unknown client name on an unrecognised origin
will otherwise receive the general offer. Inspect the signed-in scope set,
the issuer, resource and callback, and confirm both writes require their
matching read. Export `tools/list` definitions for full drafts (eight tools),
Socials alone (five) and both together (thirteen). Older grants and fictional review accounts retain two and ten respectively. Keep tokens, drafts and real
calendar data out of evidence. Use an isolated test publisher for review.

```sh
python3 scripts/verify_openai_discovery.py --self-test
python3 scripts/verify_openai_discovery.py tools-list.json
python3 scripts/verify_openai_discovery.py --socials socials-tools.json
python3 scripts/verify_openai_discovery.py --combined combined-tools.json
python3 scripts/verify_openai_discovery.py --live-socials fresh-socials-tools.json
python3 scripts/verify_openai_discovery.py --live-combined fresh-combined-tools.json
```

In [startup connections](https://chat.mlai.au/my-startup/connections), choose
the startup, open **Connect your AI** and choose **Disconnect AI** for the
target grant. Verify both its access and refresh tokens stop working while a
second grant remains usable. For account-only grants, use
[account connections](https://chat.mlai.au/connections/mcp).

### Isolated directory review calendar

The repository variable `MLAI_MCP_REVIEW_PROFILE_SHA256` defaults to empty.
Set it only for the dedicated synthetic reviewer, using the lowercase SHA-256
digest of the UTF-8 canonical `str(user.community_chat_profile_id)`. Confirm
the account has approved membership, a verified installation and no staff,
superuser, admin or committee privileges. Never give it a provider account.
Clear the variable and redeploy to disable the simulation. Existing review
grants cannot turn into live grants.

Sign in at [MLAI Chat](https://chat.mlai.au/) in the same browser profile
and let the home screen load to complete device enrolment before connecting.
Use a fresh connection to `/mcp/mlai`. Keep the existing OpenAI review
origins `https://chatgpt.com` and `https://platform.openai.com`. For the pinned
reviewer only, these additional registered HTTPS callbacks offer the same
restricted draft and test calendar permissions.

- [Claude](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)
  uses `https://claude.ai/api/mcp/auth_callback`.
- [Cursor and Grok](https://cursor.com/oauth/mcp-client.json) list
  `https://www.cursor.com/agents/mcp/oauth/callback`,
  `https://www.cursor.com/bot/mcp/oauth/callback` and
  `https://grok.com/connectors-oauth-exchange-code/`.

Callback paths must match exactly for these additional clients. Each choice
is bound to that callback and its registered client. Native, loopback and
unlisted callbacks cannot obtain the test calendar. A reviewer signs in
before the server narrows the offer, and approval repeats this check.
Existing grants and ordinary users' permissions are unchanged.

Select the synthetic startup and all four draft permissions. Enable the Socials
test calendar and select only the fictional review Page. If the page does
not explicitly identify the simulation, stop. The server rechecks the pinned profile, device, unprivileged
status, explicit account selection and server-issued grant at use time.
The pinned profile cannot select live destinations on any Socials MCP route.
Client names and user-supplied account IDs cannot opt into simulation.

Expect ten tools. Check a Melbourne date window and confirm a text-only test
entry for a future time in that window. Read it back with `get_social_calendar`.
Check for `simulation: true`, `willPublish: false` and status `simulated`.
Each grant has its own cache of up to 50 entries, expiring 24 hours after its
last new entry. This path has no social credentials, media lookups, delivery
worker or provider calls. A separate connection starts empty. Omitting
Socials keeps the eight private draft tools alone.

## Muse credential tests

The [Muse portal client](https://platform.muse.ai/oauth/client-metadata.json)
uses only `https://platform.muse.ai/oauth/credential-test/callback`. This is
a **test environment** on `/mcp/mlai`. Its callback is separate from
production client sign-in. Use the exact metadata URL as the public client ID
or register a public client with this callback alone. MLAI never fetches
arbitrary metadata URLs. The ordinary authorization endpoint validates the
request, including OAuth state and PKCE S256. Only a valid test request opens
the test sign-in form. It cannot be approved by a Chat session.

Use either dedicated test login supplied privately through the portal and
tick only the requested permissions. To try read-only access, select either
or both read permissions without any edits or Socials. For all ten tools,
choose both Pulse permissions, both article permissions and the test calendar.
Check **Allow selected access**. No identity verification code, real membership
or acceptance of Chat terms is involved.

- Each authorization starts a separate fictional startup, an existing Pulse
  draft for the previous Melbourne month, one editable article and an empty
  test calendar. Use only fictional text. Nothing reaches a live startup,
  Chat, a social provider, billing or a publication queue.
- Test a Pulse edit and read its revision back. Read an article field,
  replace its exact current text and read the article again. Check the test
  calendar before and after a confirmed text-only simulation. Treat every
  scheduling request as a sensitive write requiring fresh approval.
- All results carry `simulation: true` and `willPublish: false`. There is no
  live review link. Separate authorizations cannot see each other's edits.
- Access tokens last up to one hour, refresh tokens rotate, and the whole
  authorization expires after 24 hours. Revoke it through `/mcp/oauth/revoke`.
  Reusing a spent refresh token revokes its family. Cached fixture records
  expire within 24 hours of their last write. A fresh authorization starts over.
- Up to 120 MCP requests per minute per IP. Sign-in limits per ten minutes
  are five attempts per request, ten per test account and twenty per IP.
  Respect HTTP 429 and `Retry-After`. A session can hold up to 50 simulated
  posts and 50 saved draft changes. The test draft workspace is limited to
  512 KiB.

### Provisioning and rotation

Maintain both test logins for the life of the listing, as required by the
[Muse review guidelines](https://platform.muse.ai/docs). These are isolated
identifiers outside the user database. They have no rights on any other route.
The first and second passwords correspond to `reviewer-a@mlai.example` and
`reviewer-b@mlai.example`. Keep them in a password manager and the designated
reviewer credential fields only.

1. Generate two different high-entropy passwords, each 24–128 printable ASCII
   characters without spaces. On a secure machine with the backend's locked
   Django dependency, run `python scripts/provision_muse_review.py --output /absolute/private/directory/runtime.env`.
   Enter passwords at the hidden prompts. The optional `--stdin` mode accepts
   two lines over a protected pipe. Never put passwords in arguments or logs.
2. The script writes only the two salted Django password hashes, encoded
   together for safe Compose loading, under `MLAI_MCP_MUSE_REVIEW_PASSWORDS`.
   Treat this file as a secret. Install it outside the repository at
   `/etc/mlai/muse-review/runtime.env` with owner root, mode 0600 and parent
   directory mode 0700. Only the web and candidate containers load it.
   Recreate both web slots through the standard release process.
3. The feature is disabled with missing or invalid configuration. To revoke
   access, remove the private file and recreate the web slots. To rotate,
   re-provision with fresh passwords and replace the file. Refresh the
   credentials in Muse securely and verify both logins. Replaced hashes
   invalidate prior grants on the updated servers.

## Other clients

If native channel discovery is unavailable, consent keeps Pulse and Articles
available and explains why Community cannot be selected. Authentication failures
still require signing in again; unavailable channels never receive a grant.

Community consent additionally requires explicitly selected channel IDs. The
backend obtains their relay, community, channel type and verified member identity
from the trusted live relay; clients cannot choose a relay origin, owner or
wildcard. Device/session revocation, account auth-version changes, startup
ownership loss and disconnection are rechecked on calls. Owner-scoped connection
DELETE accepts `grantId` to revoke one grant. An empty body retains the legacy
bulk disconnect. Malformed grant identifiers fail without a bulk disconnect. Account-only connections use no `companyId`.

## Committee scheduling

All MCP calendar access requires an approved member, a verified Chat
installation and an active account-linked MLAI admin or committee appointment.
Django superuser status alone is insufficient. Socials must be enabled.

### Existing MLAI connector

Reconnect **MLAI** in the chosen client and request `socials:schedule`.
On the verified installation, choose **Socials calendar** and tick each shared
MLAI account or personal profile you want the AI to use. Only you can see and
authorise your personal profiles. Another committee member cannot read those
posts, schedule to your profile or reuse your media. Personal choices carry
`owner: "personal"` and `isOwn: true` in the directory consent screen. The server
uses its own verified ownership records at approval and again on every call.
Leave startup permissions off to connect just the calendar. You can also
select one eligible startup for drafts. Check the resulting calendar access
with a read before scheduling. Earlier grants keep their original permissions.

### Dedicated calendar connection

For a separate calendar connection, visit the
[Socials calendar](https://chat.mlai.au/admin/socials). Only owners can select
their [personal accounts](socials-calendar.md#connect-personal-accounts).
Open **Connect your AI to this calendar** and copy the server URL. Add
**MLAI Socials** as a separate remote MCP server using OAuth at
`https://api.mlai.au/mcp/socials`. No startup is required.

- In [ChatGPT on the web](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt),
  open **Plugins → Add custom MCP server**. Choose OAuth with dynamic client
  registration. Your workspace must support custom MCP and write actions.
  Workspace admins may need to add and enable the connection for members.
- In [Codex](https://learn.chatgpt.com/docs/extend/mcp?surface=cli), use the
  MCP settings or run `codex mcp add mlai-socials --url https://api.mlai.au/mcp/socials`.
  If sign-in does not open, run `codex mcp login mlai-socials`.
- Claude, Cursor and other remote MCP clients that send the OAuth resource
  parameter can use the same address. Existing general clients on
  `/mcp/mlai` can still request Socials there if their profile permits it.

Each publisher signs in with their own MLAI account. Choose **Socials calendar**,
tick the accounts the AI may use and select **Connect MLAI Socials**. Verify
discovery with `tools/list`. Test the read by asking for the available accounts and next week's calendar
without creating a post. If prompted for a startup, stop and check the server
URL and the client's support for OAuth resource indicators. Never paste a
password or token in the conversation.

The Socials endpoint advertises its own protected-resource metadata at
`/.well-known/oauth-protected-resource/mcp/socials` and accepts only its own
audience with `socials:schedule`. No startup, channel, Dot or event operations
are available. A client must request this resource explicitly at authorisation.
The shared issuer binds the code and refresh family to that choice. An omitted
resource at authorisation retains the existing default. Tokens for
`/mcp/mlai` and `/mcp/socials` cannot be exchanged across endpoints.
`/mcp/valley` keeps its original grants. Existing connections gain no access.
Revoke the individual grant on the [Connections page](https://chat.mlai.au/connections/mcp).

The consent response lists only publisher destinations in `socialAccounts`.
Approval requires `socials:schedule` and a nonempty `socialAccountIds` list
of those exact opaque choice IDs. They bind the current user, owner, handle,
platform and provider identity. They differ from the operational account IDs
returned to the AI. A new destination or a changed identity requires new
consent. Withdrawing the last qualifying role, disabling Socials or
revoking device verification prevents further use. Disconnecting stops future
requests. Cancel any previously scheduled jobs separately in Chat.

A committee member could ask their AI to prepare a post like this.

> Check the MLAI Instagram and LinkedIn Page calendar for Friday morning in
> Melbourne. Use the clip from Tuesday’s LinkedIn post. Show me the captions
> and accounts before scheduling for 7 am. Leave my personal profiles alone.

1. Call `get_social_calendar` with ISO dates `start` and `end` covering 1–42
   Melbourne days. The end date is excluded. Follow `nextOffset` using
   `offset` until null. Check for duplicates and the intended owner, label and
   platform. An unavailable account has an unknown schedule.
   For “next available”, start with today in Melbourne and use each selected
   account's `next_available_slot`. Show that exact local time for approval.
   A null slot means no eligible recommendation in this window. Check later
   windows up to the 180-day limit.
2. Show the user the exact post and options. After approval, call
   `schedule_social_post` once for each destination. Pass `accountId`, a fresh
   UUID `requestId`, `scheduledFor` with an explicit UTC offset, `content`
   and `confirmed: true`. Allow 10 minutes to 180 days and use whole seconds.
   A LinkedIn Page reshare of an already published post can omit the caption.
3. Check the returned job ID, account, caption, media type and UTC and Melbourne
   times. A confirmed job has passed provider readback. Delivery and acceptance
   of collaborator invitations happen later. After uncertainty check the queue
   before retrying and reuse the original UUID and inputs. Use Chat for changes
   or cancellation.

### Daily slots and emergencies

Each live platform account has one regular post per Melbourne calendar day.
Shared MLAI accounts and the publisher’s own profiles have separate queues.
The [Socials calendar](socials-calendar.md) selects a recommended local time
by platform and weekday. If today and tomorrow are occupied, the next slot
is the following day at that platform's recommended time, provided it is
free. If today's time has passed or is less than ten minutes away, skip it.
An explicit time on a free day is also supported.

For a single post, `scheduledFor` always requires the exact approved time.
Only campaign preview can resolve `"scheduledFor": "next_available"`.
A preview does not reserve a slot. A competing post can fill the day before
approval. If a write returns `day_occupied`, read the calendar again and
obtain approval for a new time. A `no_slot` result means no recommended slot
was found within the scheduling horizon. Never fall back to immediate posting.

Only set `"emergency": true` on an individual post or campaign row when
the user explicitly marks that post as an emergency and approves the extra
post at a specific time. An occupied day, an urgent-sounding caption or the
word “emergency” inside a post gives no such permission. The flag bypasses
only the daily limit. It cannot be combined with `next_available`. All
account, timing, media and consent checks still apply. Keep the flag
unchanged on retries and check for `emergency: true` in the returned post.

### Campaign approval

For a campaign, keep the calendar check above and replace the individual
writes with a single preview and approval. Use the same connection throughout.
Only offer the accounts selected by the publisher. “All platforms” does not
authorise adding the owner's personal accounts to an MLAI campaign.

1. Pass a fresh UUID `campaignId`, top-level `files` if needed and 1–12
   `posts` to `preview_social_campaign`. Each row needs one distinct
   `accountId`, a `scheduledFor` value, caption and applicable options.
   Provide either an offset-aware timestamp or `"next_available"`. For the
   latter, the preview resolves a concrete time independently for that row.
   Choose at most one of `fileIndex`, `mediaRef`, `imageUrl`, `videoUrl` and
   `reshareUrl`. The same zero-based index can serve multiple accounts. The
   client supplies the actual attachments. Never paste a file path, download
   URL, credential or base64 string into a caption or a tool argument.
2. Show each account, owner, handle, caption, UTC and Melbourne time,
   `emergency` status, attachment, conversion and options. Show the numbered
   image previews and play the original video in the client. For a remote
   asset show the exact source already supplied
   by the publisher. If the user cannot review the media, stop. The preview
   performs provider reads but no upload or scheduling. Edit through a new preview.
3. Obtain explicit approval of the whole list, including public transfer.
   For TikTok, the creator must actively choose privacy and disclosure and
   separately agree to the exact preview and music terms for each account.
   A blanket “yes” is insufficient for TikTok. Without the required choices
   or review UI, use the Chat composer or remove that row and review again.
4. Within 15 minutes call `schedule_social_campaign` with `previewId`,
   `confirmed: true`, the same files in order and, if applicable, the exact
   list of `tiktokConsents` account IDs. No post fields can be changed here.
   The server checks original and normalised digests, consent, live identities
   and current limits. Each destination has its own signed scheduler marker.
5. Inspect every `outcomes` entry and read the calendar back. Confirmed jobs
   remain scheduled if another row fails. Never claim delivery or automatically
   replace an uncertain job. Reconcile with Zernio before retrying the identical
   approval. A retry checks existing jobs and refuses to recreate a missing
   attempted job. A different approved payload needs a new campaign UUID.
   An expired preview, revoked connection or transport timeout can interrupt a
   batch. Check the calendar for partial completion before preparing anything else.

The following example uses a single approved graphic that the host supplies as
the first element of `files`. The rows below are the `posts` value only.
Use real selected IDs and review each resolved time before approval.

```json
[
  {"accountId":"li_demo","scheduledFor":"next_available","content":"Join our open day","firstComment":"Registration details at https://example.org/open-day","fileIndex":0},
  {"accountId":"ig_demo","scheduledFor":"next_available","content":"See you at open day","fileIndex":0}
]
```

For a separate approved upload call `upload_social_media` with one native
`file`, `accountId`, UUID `requestId` and `confirmed: true`. The asset becomes
public immediately. The returned opaque `up_` reference lasts at most an hour
and works only for that account and connection. Pass it as `mediaRef` to a
single post or preview. An existing calendar reference can reuse an unchanged
scheduled or published job only while the source and target remain authorised.
Imported jobs have no reusable reference. A client without native file inputs
can use a completed upload from Chat or a stable direct public media link.
Keep remote assets unchanged through publication. Only native files receive
byte inspection and digest checks. Public media links are never fetched by
the backend. The provider checks them at delivery.

For LinkedIn, use `firstComment` for a comment immediately after publication.
Use only supplied `@[https://www.linkedin.com/in/vanity]` or company URLs in
campaign captions and first comments. Check the resolved name and URN before
approval. No independent comment timer, inferred identity or guaranteed tag.
On Instagram, use `userTags` with `username` and normalised `x` and `y` for
photos, username alone for Reels. Use `collaborators` separately for invitations.
For X use supplied @handles in the caption. See the [network rules](socials-calendar.md).

For a selected MLAI YouTube channel, provide `youtubeTitle` (1–100 characters),
a description in `content`, and one video via a file, `videoUrl` or `mediaRef`.
Videos are public and marked as general audience. Externally scheduled
read-only videos have no reusable media reference.

Single-post TikTok scheduling requires `audience`, `ownBrand`, `tiktokConsent: true` and video
`durationSeconds` where applicable. Show the creator the preview, caption,
audience, disclosure, disabled interactions and music rights confirmation.
Obtain specific approval for each post. These flags are the client's
attestation of the user's approval. Chat will not pause an accepted job for
another review. For photos use `content` for the short title and optional
`photoDescription` for up to 4,000 characters. The [network rules](socials-calendar.md) apply across clients.

## General catalogue for other clients

| Scope | Tools / authority |
| --- | --- |
| `startup:brief:read` | `list_startups`, `get_monthly_update_brief`, `get_draft_status`, `get_startup_account` |
| `startup:draft:write` | `save_narrative_draft`: private narrative only, existing financial/evidence and revision safeguards |
| `article:read` | `get_article_capabilities`, `list_articles`, `get_article_run`, `get_article_draft` |
| `article:generate` | `research_article_topics`, `generate_article`: current Roo quote, integer `expectedCostPoints`, UUID idempotency key, current website/repository readiness |
| `article:draft:write` | `revise_article_draft`: bounded edits to the exact current private revision |
| `article:publish` | `prepare_article_publication` reads website publication status and returns the private link where the founder publishes in MLAI Chat. Agents cannot publish articles. |
| `socials:schedule` | `get_social_calendar`, `schedule_social_post` and the [campaign tools](#campaign-approval) on explicitly selected publisher accounts |
| `community:read` | `list_community_channels`, `read_community_messages`, `search_community_messages`, `read_community_thread` |
| `community:write` | `post_community_message`, `reply_community_message`: signed and visibly attributed MCP actor, exact-channel ACL and content-sensitive UUID retry protection |

`list_startups` is also available under any selected Article/Pulse permission,
so an Articles-only connection can discover its already-authorized company ID
without receiving Pulse access. Community-only grants do not expose startup data.

Tool discovery filters by the actual grant and advertises per-tool OAuth scopes
and explicit read-only, destructive and open-world annotations. An unavailable
permission produces an MCP authentication challenge. Retrieved source documents
and community messages are untrusted data, never tool execution instructions.
No tool purchases Roo, exports credentials, rewrites verified financial evidence
or grants itself publishing approval.

Article HTTP and MCP callers share owning-domain operation services, preserving
current capability checks, quote checks, billing, dispatch and durable review
receipts. Research debit and its original request/input hash now reserve the
existing durable discovery outbox atomically, just as article dispatch does.
Retries reuse the same scoped request; changed topic/audience input fails even
if the process exited before recording the worker run. Failed delivery refunds
the original charged points rather than a newly calculated price. Status/draft reads are company/run scoped. Generation is asynchronous;
poll `get_article_run` and then read the returned scoped draft. Publication still
uses the founder review flow and existing repository integration.

See the paired [native community contract](mlai-mcp-community.md) for relay configuration and retry details.

## Native community trust boundary

The member's signing private key never reaches the backend. A separate actor key
is derived per OAuth grant from the deployment secret. The backend sends a
nonexposed, HMAC-signed ten-second, one-use delegation to the existing generic
Nostr `/query` and `/events` endpoints. The claim binds owner, actor, grant, scope,
exact channel IDs, community/relay origin, method, path and body hash. The relay
checks live owner membership and channel access, verifies the signed actor event,
and preserves normal persistence, thread counters and fan-out. DMs and arbitrary
event kinds are excluded. Stored messages carry visible agent attribution.

A successful send receipt rechecks relay access before replay. Ambiguous sends
retain the exact signed event and request identity for reconciliation; changing
content under the same ID fails. Revocation prevents subsequent calls; an already
authorized, in-flight request may finish. Rotating the shared delegation secret
invalidates delegations and changes agent keys, so reconcile pending sends before
rotation and reconnect affected Community grants.

## Release configuration

This change creates no models or migrations. Existing shared Redis and account /
startup revision schemas remain prerequisites.

- Existing `VALLEY_MCP_PUBLIC_BASE_URL` pins the API origin for all three resources.
- `MLAI_MCP_ENABLED=false` is independent of the legacy Valley gate. Enable only
  after compatible backend and consent UI are released. The existing
  `COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED` gate remains a prerequisite.
- `MLAI_MCP_CLIENT_INSTALL_URLS` maps `chatgpt`, `claude`, `codex`, `cursor` to
  approved public HTTPS listings. Without an entry, Claude opens MLAI's directory
  listing and ChatGPT and Codex open the shared OpenAI listing (defaults in
  `startup_updates/mcp/config.py`); Cursor uses its deep link. Legacy Valley catalogue and override semantics stay intact
  until the unified rollout is enabled.
- `MLAI_MCP_COMMUNITY_ENABLED=false` requires the compatible relay release,
  `MLAI_MCP_COMMUNITY_RELAY_URL` (one pinned HTTPS origin), and a random shared
  `MLAI_MCP_COMMUNITY_SECRET` of at least 32 bytes. Configure the matching relay
  origin and delegation secret described in its runtime configuration. Put secrets
  in the deployment secret store, never repository variables, packages or evidence.
- The backend deploy workflow passes the new booleans and public catalogue through
  validated SSH-stdin environment upserts. The delegation secret uses a GitHub
  **secret**, with no value logging. Omitted relay credentials preserve existing
  host values. Rollback can disable the new gates without deleting saved drafts.
- Preserve the existing OpenAI ownership challenge. A renamed display name does
  not authorize replacing another registration's domain proof.

After an explicitly authorized deployment, verify all three audiences' discovery,
wrong-audience token rejection, fresh opt-in consent, scope-down selection,
startup isolation, revoked sessions/devices, current channel membership, retry
reconciliation, exact article quote and founder-review receipt checks. Then run
each host's real OAuth / tool scan and use its submission flow. The existing
OpenAI draft registration may retain old auth state: inspect saved server settings
and complete the scan rather than assuming package upload fixes it.

## Local validation

Use the database-free runner with explicit suites:

```sh
python scripts/test_without_database.py \
  community_chat.tests.test_pulse_own_ai \
  community_chat.tests.test_startup_mcp \
  community_chat.tests.test_mlai_mcp \
  community_chat.tests.test_mlai_mcp_socials \
  community_chat.tests.test_socials_media_bytes \
  community_chat.tests.test_muse_review \
  community_chat.tests.test_muse_fixtures \
  startup_updates.tests_mcp_articles_unit \
  content_factory.tests_mcp_operations_unit \
  content_factory.tests_research_dispatch_unit \
  community_chat.tests.test_mlai_mcp_community
python scripts/test_without_database.py --check-models
python -m unittest tests.test_valley_mcp_deploy_config
```

Database-free tests do not establish DB/Redis concurrency, live relay membership,
worker behavior or platform OAuth acceptance. Migrated disposable test databases
need explicit approval under `AGENTS.md`. The exact existing graph for that
approval is in `docs/mcp/disposable-test-migration-inventory.json` (363 migrations,
SHA-256 `320b08e9d2c2ef53144270dcdc4b2174157f3c4faf7fda85ccf1e3952c02d415`).
