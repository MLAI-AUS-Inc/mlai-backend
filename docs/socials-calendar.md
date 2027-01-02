# Socials calendar

**Admin → Socials calendar** shows new LinkedIn, Instagram, Facebook Page, TikTok, X and YouTube jobs created in MLAI Chat or through the [committee MCP tools](mlai-mcp.md#committee-scheduling).
The updated MLAI connector for ChatGPT and Codex offers optional Socials access
to eligible publishers. It can read the queue and schedule posts for selected
shared MLAI accounts and the publisher’s own personal profiles. Membership never
grants access to someone else’s profiles, posts or media.
Publishers can expand **Connect your AI to this calendar** for the dedicated
MLAI Socials OAuth URL. The calendar response includes `socials_mcp_url` only
when MCP is available and at least one returned account allows scheduling.
Each person must consent to the exact accounts in Chat. Scheduled jobs stay in
the calendar if that connection is later revoked.

Zernio holds the only delivery queue. A move in Chat updates the same Zernio job.
Moving that job in Zernio changes the time shown on the next Chat refresh.
Desktop refreshes on focus, once a minute while active and on manual refresh.
Standard scheduling needs no new worker. A LinkedIn Page
reshare of a future original requires a [one-shot follow-up](socials-reshare.md)
after publication. A calendar entry alone does not arrange this follow-up.

The native schedulers are separate. Jobs created there or
directly in Zernio are outside this calendar. A confirmed schedule means the job
was read back from Zernio and was still editable. Delivery can still fail later.

## Daily slots

Each platform account has one regular post per Melbourne calendar day, shared
across all publishers. A personal profile has its own schedule. Existing bookings
stay in place, even on dates with several posts.

**Next available** finds the first free day whose recommended time is at least
ten minutes away. For example, if Instagram has posts today and tomorrow,
the composer suggests the day after tomorrow at Instagram’s time. LinkedIn can
still use today if its time is ahead and its queue is empty. Selecting another
account looks up a fresh time. Publishers can choose a specific time on a free
day. No post is sent by looking up a slot.

| Melbourne hour | Mon | Tue | Wed | Thu | Fri | Sat | Sun |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Facebook | 19 | 19 | 19 | 18 | 18 | 10 | 19 |
| Instagram | 20 | 20 | 20 | 20 | 18 | 19 | 20 |
| LinkedIn | 09 | 09 | 09 | 09 | 09 | 09 | 19 |
| TikTok | 19 | 19 | 21 | 09 | 09 | 14 | 19 |
| X | 20 | 19 | 19 | 19 | 19 | 20 | 20 |
| YouTube | 20 | 20 | 19 | 19 | 16 | 19 | 19 |

These are starting recommendations. The first five rows adapt
[Sprout Social’s Australian windows](https://sproutsocial.com/insights/best-times-to-post-on-social-media-australia/)
to the same local clock hours year-round. YouTube uses
[Buffer’s Shorts research](https://buffer.com/resources/best-time-to-post-on-youtube/).
The [policy table](../community_chat/socials_slots.py) follows Melbourne daylight
saving. Review it against the account’s own engagement data when available.
No analytics access is required.

The server checks the live Zernio queue again under a shared destination and
date lock before creating or moving a post. It counts scheduled, publishing,
published and uncertain jobs, including emergencies and jobs hidden from the
calendar for the same account. Drafts, cancelled and failed deliveries do not
occupy a slot. Moving a job excludes itself, and cancelling frees the date.
External schedulers and direct provider edits cannot be locked by Chat.
No recommendation is a reservation. On a conflict, review the new time before
resubmitting. A failed lookup never triggers immediate publication.

Only an explicit **Emergency** selection can add another post on a busy day.
Send the boolean `emergency: true` on that create or move. This does not bypass
publishing permissions, media checks, review, lead time or TikTok consent.
The scheduler stores `mlaiEmergency` in private job metadata, separate from
the caption. Chat verifies it from the provider and exposes `emergency: true`
on marked posts. A new move needs a fresh selection to retain emergency status.
Use the [MCP approval workflow](mlai-mcp.md#daily-slots-and-emergencies) for AI scheduling.

## Committee access

Use **Admin → Users and teams** to grant or withdraw an MLAI admin or committee
role. The calendar appears on the next admin access refresh when Socials is
enabled, including before the first connection. The server rechecks the active
appointment on each request and on each MCP tool call. A verified Chat
installation is required. An active superuser has independent access in Chat.
MCP access always requires an active, linked admin or committee appointment.
Partner, portfolio lead, Slack-only and relay moderator roles
do not qualify. Remove every qualifying appointment when someone leaves.

| Person | MLAI accounts | Own personal accounts | Another member's personal accounts |
| --- | --- | --- | --- |
| Active MLAI admin or committee member | Read, schedule, move and cancel | Connect, read, schedule, move and cancel | Hidden and denied |
| Former member without another qualifying role | Denied | Denied | Denied |

Imported read-only posts and scheduler restrictions still apply. Ownership
is checked for media uploads and reuse, editing and AI consent as well as
creation. Personal schedules appear in the owner's **Personal** filter.
An AI can only read and schedule for the exact destinations chosen at consent.
No AI connection can enrol a new account.

When a role ends, review the Zernio queue and dashboard independently.
**Revocation blocks future access through Chat and MCP.** It leaves queued
jobs, provider logins, an already opened OAuth flow and billing in place.
Cancel unwanted jobs before disconnecting anything. A returning member again
sees their own verified identities. They can revoke individual AI connections
in [Connections](https://chat.mlai.au/connections/mcp).

## Configure the MLAI accounts

1. For a new installation leave `SOCIALS_ENABLED` off during setup. An authorised operator
   connects the [LinkedIn Page](https://docs.zernio.com/platforms/linkedin) and
   [professional Instagram account](https://docs.zernio.com/platforms/instagram)
   (Business or Creator) through Zernio's [posting-only flow](https://docs.zernio.com/guides/connecting-accounts#scopes).
   Use an MLAI-only profile. Avoid the default full-access flow. Stop if consent
   includes ads, leads, inbox access or an unexpected identity.
   Verify direct dashboard access for emergency cancellation before enabling writes.
2. Use the [Zernio v2 API](https://zernio.com/openapi-v2.json) to check each
   `GET /v2/accounts/{accountId}`. Copy `id`, `platform`, `profileId`,
   `platformUserId` and `username` exactly into the matching fields below.
   Keep IDs as strings. Verify the account is connected, active, enabled and
   does not require reconnection. Check the LinkedIn Page name and organisation
   URN in `GET /v2/accounts/{accountId}/destinations`. Verify the intended Page
   has `kind: organization` and `isDefault: true`. Copy the full `urn` only for
   MLAI LinkedIn. Changing the default can change the account's platform ID.
3. Set `SOCIALS_ZERNIO_KEYS` in the backend secret store. Both production web slots read
   the owner-only `/etc/mlai/socials/runtime.env`. Store the Socials settings
   there so only the web slots receive the key. Its value is a JSON
   object mapping each Zernio profile ID to a key scoped to that profile.
   Use `scope: profiles`, `permission: read-write`, `canCreateProfiles: false`
   and restrict resource groups to `accounts` and `publishing`. The dashboard
   currently warns that Accounts may still allow new profile creation even with
   that option disabled. Treat the key as capable of creating profiles.
   Never put keys,
   OAuth tokens or raw provider responses in Chat, client settings, logs or tickets.
4. Set `SOCIALS_ACCOUNTS` to a JSON array of up to 32 unique destinations.
   The following two entries use fictional identifiers. Replace every identifier
   and verify the labels against the actual publishing identities.

```json
[
  {
    "id": "li_demo",
    "platform": "linkedin",
    "profile_id": "team_demo",
    "platform_user_id": "li_actor_demo",
    "username": "mlai_demo",
    "organization_urn": "urn:li:organization:123456",
    "label": "MLAI LinkedIn Page",
    "owner": "mlai"
  },
  {
    "id": "ig_demo",
    "platform": "instagram",
    "profile_id": "team_demo",
    "platform_user_id": "ig_actor_demo",
    "username": "mlai_demo",
    "label": "MLAI Instagram",
    "owner": "mlai"
  }
]
```

Every configured `owner: "mlai"` destination is shared with the live roster,
including anyone previously listed only as a viewer. Legacy `viewers` and
`publishers` no longer control access. Audit the configured owners before
rollout. Keep existing personal grants with the owner's exact
`community_chat_profile_id` UUID as `owner`, the dedicated profile and key,
and no organisation URN. If legacy lists remain on a personal entry they may
contain only its owner. Do not relabel personal accounts as MLAI. Keep existing
provider IDs, relay URL and signing secret stable to preserve queued jobs.

Apply the reviewed `community_chat.0030_personal_social_accounts` migration
before serving this version. It creates two empty tables, with no backfill
or scheduled post changes. The ownership check uses these tables even with
personal sign-in disabled. Enable `SOCIALS_ENABLED=true` on both API slots.
Malformed grants or conflicting identities fail closed. An empty, valid
configuration returns a calendar with no posts.

## Connect personal accounts

1. Provision a separate restricted [Zernio key for profile creation](https://docs.zernio.com/v2/profiles/create-profile)
   with Accounts and Publishing read/write permissions and `canCreateProfiles`
   enabled. Isolate this credential from the existing team and personal profiles.
   Use a dedicated workspace or private seed profile. Restrict provider dashboard
   membership separately. A Zernio workspace administrator may have direct access.
   Review [account and X costs](https://zernio.com/pricing/) with the committee.
2. Store the key only as `SOCIALS_PERSONAL_ZERNIO_KEY` in the owner-only Socials
   environment on both web slots. A missing key or one shared with a static
   destination disables new sign-ins and hides self-service accounts. Keep
   it stable or rotate to another key with access to the same private profiles.
3. In **Admin → Socials calendar → Add a personal account**, choose a network
   and confirm ownership and approval for charges. Follow the private Zernio
   link. Use a LinkedIn member profile, a professional Instagram account, X,
   TikTok or a YouTube channel. Facebook personal publishing is unavailable.
   Add one personal account per network. Never forward the login link.
4. Return and choose **Check connection**. The pending action survives a reload.
   The [hosted connection](https://docs.zernio.com/v2/connections/create-connection)
   requests posting access. Chat checks the connection, profile, account, granted
   capability and platform identity before saving the verified destination.
   A failed or expired sign-in can be restarted. If a profile contains an
   unexpected account, contact the workspace operator to reconcile it in Zernio
   before trying again. Do not start another paid login to fix an uncertain result.
5. Check the private account label and **Personal** filter. Reconnect an AI and
   select the new account explicitly to use it there. A changed identity or
   LinkedIn default blocks publishing. Verify any change at the provider before
   updating a binding. The app never accepts an owner, profile ID or OAuth token
   from the client.

Before rollout, test with two verified members and one unprivileged account.
Check shared visibility, separate private accounts and the empty calendar.
Withdraw one appointment with the editor open and verify denial on refresh,
upload, scheduling and a previously authorised MCP connection. Grant a new
member access and check that shared accounts appear without editing settings.
Use only approved test identities for any live OAuth checks. A successful
login may incur charges before the final Chat check.

## Limit access at connection time

Use the [v2 connection endpoint](https://zernio.com/openapi-v2.json), one
`POST /v2/connections` per destination with the chosen `profileId` and
`scopes: ["posting"]`. Omitting scopes can grant access to ads and leads.
These minimal examples show the bodies only.

```json
{"platform":"linkedin","profileId":"team_demo","scopes":["posting"],"hostedSelection":true}
```

```json
{"platform":"instagram","profileId":"team_demo","scopes":["posting"],"loginMethod":"instagram_login","expectedUsername":"mlai_demo","forceReauth":true}
```

Use the private `authUrl` from each response only in the operator's browser.
Confirm the intended LinkedIn organisation in the picker and require an exact
Instagram handle match. The LinkedIn member who authorises an organisation may
also grant member publishing rights. Review the consent screen. Restricting what
the backend API key can do does not narrow a previously granted provider token.
Verify the connection's granted scopes and Page before adding an account grant.
Keep the account setup key out of Chat and revoke temporary keys after testing.

## AI clients

Use the live roster for shared accounts and the signed-in owner for personal
accounts. Members choose a subset when connecting their AI. New destinations
do not extend an existing consent. The MCP shares the verified admin gate, account throttle,
provider identity checks, write audit and readback. It exposes calendar reads
and new scheduled posts, including [approved campaigns](mlai-mcp.md#campaign-approval) and public uploads. See the [setup and example](mlai-mcp.md#committee-scheduling).

## Admin API

All routes below are relative to `/api/v1/community-chat/admin/socials/` and
use the [MLAI admin gate](../community_chat/admin_access.py), throttling and
`Cache-Control: no-store`. Send JSON bodies for writes except for multipart photos. Only offer the new options when the selected
account returns `supports_video: true`. Send posts using them to `posts/` so
an older deployment cannot silently drop fields and create a text-only job.

| Method and relative path | Request | Successful response |
| --- | --- | --- |
| `GET ?start=YYYY-MM-DD&end=YYYY-MM-DD&include_x=1&include_youtube=1` | 1–42 Melbourne calendar days, start inclusive and end exclusive | `accounts`, `posts`, `checked_at` and optional `personal_connections` with network and available or pending status |
| `GET ?next_slot=ACCOUNT_ID` | One authorised publisher account, up to 180 days ahead | `scheduled_for` (UTC) and `melbourne_time` (same instant with local offset) |
| `POST personal/connect/` | `platform`, `confirm_cost: true` | Private, short-lived `auth_url` for this member only |
| `POST personal/complete/` | `platform` | `status` of `pending`, `expired` or `connected` |
| `POST` at the base path | `account_id`, `request_id` (UUID), `content`, `scheduled_for`, optional `image_url` for X, LinkedIn and Facebook, required for Instagram and TikTok | `confirmed: true` and `post` |
| `POST posts/` | Same identity, time and request fields. Add one of `video_url`, `image_url` or `reshare_url` and the applicable network fields below | `confirmed: true` and `post` |
| `POST uploads/image/` | Multipart `account_id`, UUID `request_id`, and one `file` | Completed public `image_url` and `conversion` |
| `POST uploads/` | `account_id`, `request_id` (UUID) and `size_bytes` from 1 through 524288000 | `upload_url` and `upload_token` |
| `POST uploads/complete/` | Same `account_id` and signed `upload_token` | `video_url` for reuse across jobs |
| `POST {post_id}/move/` | `account_id`, `revision`, `scheduled_for` | `confirmed: true` and `post` |
| `POST {post_id}/cancel/` | `account_id`, `revision` | `confirmed: true` after deletion and a subsequent provider 404 |

Each available, writable account includes `next_available_slot` as a Melbourne
ISO timestamp or null when no recommendation falls in the requested period.
The dedicated next-slot lookup returns 409 `no_slot` when the horizon is full.
An occupied create or move returns 409 `day_occupied` without changing the queue.

Use one destination per job. For scheduled posts the profile is identified
by the destination. Zernio can return a null top-level `profileId` and repeat
the effective time on the destination. A conflicting profile blocks access.
A different destination time makes the job read-only.

Send an ISO 8601 time with an explicit offset or
`Z`, whole seconds, 10 minutes to 180 days ahead. Job timestamps use UTC. LinkedIn
supports 1–3,000 characters with one optional photo or video. A LinkedIn `first_comment` (up to 1,000 characters) goes out immediately after publication. A LinkedIn
organisation can instead share an existing published post with `reshare_url`
and optional commentary. Supply a LinkedIn post link or a share, ugcPost or
groupPost URN. A personal member and the organisation use separate grants,
profiles and keys. Do not change the team's default to the member.

YouTube is opt-in for clients that send `include_youtube=1`. Connect the
MLAI channel with posting access on the shared profile. Pin its channel ID
in `platform_user_id` and its exact provider username. Use self-service for personal channels. Send `video_url` with one compatible video, a single-line
`youtube_title` (1–100 characters) and a description of up to 5,000 characters in `content`.
Videos are public and marked as general audience. YouTube classifies
square or vertical videos up to three minutes long as Shorts.

To display previously scheduled YouTube videos, list their exact provider
post IDs in the shared account's optional `readonly_post_ids` array.
Verify the channel, profile and video before adding each ID. These jobs
remain managed in Zernio. Chat checks the destination and profile on every
read and excludes unsigned jobs from moves, cancellations and media reuse.

Instagram requires 1–2,200 characters and a JPEG, PNG or video for a Reel. `user_tags` can specify up to 20 distinct Instagram usernames, each with both `x` and `y` between 0 and 1 for a photo, neither for a video. Use
`collaborators` for up to three different public Business or Creator handles
other than the posting account. A caption mention is separate. Confirm acceptance
in Instagram. The provider may publish without the collaborator. Check the post
for `invitation_failed` and `dropped_collaborators` after publication.
Returned posts can include `media_type`, `collaborators` and `reshare_url`.

When a new post uses a Zernio upload, Zernio can move the same file from
`/temp/` to `/media/` on `https://media.zernio.com`. Chat accepts this change
only when confirming a create with the identical filename and media type. If confirmation
fails, refresh and inspect the saved post before retrying.

### Attachments and native photos

Use stable public HTTPS links without credentials, queries or fragments.
All five photo destinations take JPEG and PNG. X, Facebook and TikTok take
WebP links. X, Facebook and LinkedIn take GIF links. Facebook also takes BMP
and TIFF. All six networks take MP4 and MOV links. TikTok and YouTube also
take WebM, LinkedIn and YouTube take AVI, and YouTube takes WMV, FLV and 3GP.
Keep files available through delivery. Watch pages and private links are invalid.

Chat accepts a single JPEG, PNG, WebP, BMP or still GIF through **Upload photo**.
MCP file inputs use the same inspection path and also accept self-contained
MP4/MOV video. Source images must be at most 20 MiB, 16 megapixels and
8,192 pixels on each side. Check MIME and bytes, apply orientation, strip
image metadata, preserve PNG when possible and use fixed JPEG settings for
oversized outputs. JPEG conversion flattens transparency on white. TikTok
photos fit inside 1080 × 1920. Inspect the result before scheduling.
Animated uploads, unknown codecs and external video references fail closed.
Video inspection checks container headers, a sample, codec, duration and
dimensions without decoding the entire stream. Video bytes and metadata
remain unchanged. Remove private metadata before giving the file to the client.

MCP allows 500 MiB total per call, 300 MiB per Instagram video and the
destination limits in [the inspector](../community_chat/socials_media_bytes.py).
The backend downloads only native [file parameters](https://developers.openai.com/plugins/reference#define-file-inputs)
from exact `SOCIALS_FILE_HOSTS` over validated TLS with public DNS addresses
pinned per request. No redirects, ambient credentials or user URL fetching.
The client must resupply files after approval. Configure the same exact
origins and shared OAuth cache on both web slots. Allow sufficient temporary
disk and test ingress, proxy and worker timeouts with representative files.
The 45 second download budget and client limits can reduce the effective size.
Check the 21 MiB multipart request ceiling on the admin image path. Avoid
logging bodies, download URLs, signed PUT addresses or previews.
A completed upload is public even after cancellation. Zernio retains the queue.
The shared cache stores previews for 15 minutes, upload references for an hour
and campaign fingerprints and attempt markers for 181 days. Cache loss removes
local replay protection. Reconcile provider markers before any retry.

Provider references include the [v2 contract](https://zernio.com/openapi-v2.json),
[LinkedIn mentions](https://docs.zernio.com/platforms/linkedin),
[Instagram](https://docs.zernio.com/platforms/instagram),
[Facebook](https://docs.zernio.com/platforms/facebook/media),
[X](https://docs.zernio.com/platforms/twitter/media),
[YouTube](https://docs.zernio.com/platforms/youtube/media) and
[TikTok](https://docs.zernio.com/platforms/tiktok/posts).

### Native video

Use a direct public HTTPS MP4 or MOV link in the composer. A YouTube page cannot serve as
the file. For an upload, request a ticket for one approved MP4. The browser sends
the file directly to the exact signed storage address with PUT and
`Content-Type: video/mp4`, no credentials, no redirects and no referral URL.
After storage confirms the upload, call the completion route within one hour
as the same verified publisher. The server confirms the media ID and public
URL against the signed ticket. Never log upload tickets, PUT URLs or provider
keys. Treat the uploaded asset as public even if scheduling is cancelled.
Use an approved preview origin such as `https://media.zernio.com`. On a provider
host change, review the exact origin in the API, web composer, Caddy and smoke
tests together. Do not broaden the site policy to wildcard storage domains.

Reuse copies the video and caption and suggests a fresh time for the destination. Review each destination and use
a fresh request ID for the new job. Confirm the exact video and platform
options on readback. Moving the job preserves the original media and network options.

### Other networks

X uses the Zernio platform value `twitter`. Clients must request `include_x=1`
to see X accounts and posts. Older clients retain their existing networks.
Use a separate posting-only connection for each handle. Pin its exact username,
profile and platform user ID. Use a dedicated restricted key and profile for a
legacy personal handle and verify who administers the Zernio workspace. Leave paid
analytics and inbox polling off. Check prepaid balance before real delivery.
Chat accepts one post up to 280 characters and an optional photo or video.
Use @username in the caption for a mention. Scheduled X posts do not trigger
a top-up when the prepaid balance is zero. X also applies
its own weighted character limit. Threads and articles are outside this pilot.

Static Facebook and TikTok entries require `owner=mlai`. Use the Instagram
grant format with the correct platform and account identifiers. Personal TikTok
uses the hosted connection above.
For Facebook store the full `platformUserId`, including any member prefix.
The numeric suffix after `:page:` must match the default Page destination. The publisher pins `pageId` on every new job.
Personal Facebook profiles cannot auto-publish. Facebook accepts the same
text and optional image or video as LinkedIn. Keep Facebook images within 10 MiB.

TikTok accepts one photo with a 1–90 character title without hashtags or links,
optional `photo_description` up to 4,000 characters, or one video with a 1–2,200 character caption. Choose `audience` from the live
`audiences` list for photos or `video_audiences` for video. Send the preview's
`duration_seconds` for video and enforce `max_video_seconds` on the client and
again against the current posting limit at creation. Set `own_brand` explicitly.
Only submit `consent: true` after the creator has reviewed the preview, caption,
audience, disclosures and music confirmation. Comments, duets, stitches and
automatic music are off. Zernio may still retry a rejected photo with
commercial music. The creator must accept that possibility. Show the current
creator nickname and follow [TikTok’s sharing guidelines](https://developers.tiktok.com/docs/en/content-sharing-guidelines). Paid partnerships and AI-generated clips are outside
this workflow.
Missing audiences disable creation while retaining access to existing jobs.
Check the provider readback for both privacy and disclosure before enabling use.
Test each new destination separately and verify cancellation before rollout.

Treat any account with `available: false` as an unknown schedule. Respect
`can_publish` and each post's `can_edit`. Move or cancel only eligible scheduled
posts at least ten minutes out. Use the latest opaque `revision`. A shared cache
claim guards competing Chat edits for 60 seconds. Zernio dashboard edits can
still race with a write. Check the resulting state after any concurrent change.

On 400 correct the inputs, on 403 check grants and installation, on 409 refresh
and review the current job, and on 429 back off. **After a timeout, 503 or
unconfirmed change, inspect Zernio before retrying.** A write may have succeeded.
Use a fresh request UUID for each deliberate new job and reuse it only for an
unchanged retry. Never create a replacement to resolve an uncertain result.

## Verify both directions without publishing

Run the offline checks first with `python scripts/test_without_database.py community_chat.tests.test_socials_unit community_chat.tests_socials_zernio community_chat.tests.test_socials_uploads community_chat.tests.test_socials_media_bytes community_chat.tests.test_socials_reshare community_chat.tests.test_mlai_mcp_socials`.
These tests use simulated responses. They cannot verify live scheduling.

Only an authorised operator should run the following live check. It creates a
real queued job. Keep Zernio open throughout and cancel in the same session.
Test the MLAI LinkedIn Page first and professional Instagram second, one at a time.

1. Verify the identity and account availability in both tools. Choose three
   distinct Melbourne times at least 30 days ahead, all inside the displayed range.
2. In Chat schedule a harmless, unique test caption at the first time. Use an
   approved public JPEG for Instagram. In Zernio verify exactly one job for that
   identity with the expected time, content and media. Track its ID privately.
3. Move it in Chat to the second time. Verify that same ID moved in Zernio and
   no job remains at the first time.
4. Move the same job in Zernio to the third time. Refresh Chat, verify that it
   moved once, and confirm that the old slot is empty and the job remains editable.
5. Cancel in Chat. Independently verify no pending copy in Zernio at any time
   and refresh Chat. Record only the platform, times, result and cleanup check.

If any step fails, stop and immediately find and cancel every remaining test
job directly in Zernio. Recheck both queues and escalate any uncertain cleanup
to the account owner. Do not publish a test post. Keep other platforms disabled
until both accounts pass. This exercise checks schedule changes and cancellation
only. It provides no evidence of actual delivery.

## Disable or rotate

**Disabling Chat leaves queued jobs live.** Reconcile and cancel unwanted jobs
in Zernio before disabling the flag, removing access or rotating credentials.
The [calendar service](../community_chat/socials.py) recognises a signed
`externalId` bound to the relay, destination and owner. Changing the signing
secret, relay URL or bound identities, or stripping that marker, can hide jobs
that are still scheduled. Recheck the provider queue after any such change.
