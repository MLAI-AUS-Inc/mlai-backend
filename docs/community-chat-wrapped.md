# MLAI Wrapped self-serve API

MLAI Wrapped is a member's year-in-review video. A member opts in on their MLAI
Chat profile, uploads one photo of themselves, and later watches and shares the
finished video. This page is the contract for the MLAI Chat desktop, browser and
mobile clients, for the operator who makes the videos, and for the public share
page.

In this first step an operator makes each video by hand and uploads it through
the admin endpoints. A later step moves the making into media-intel. The member
endpoints, the states and the response shapes below do not change between the
two steps.

- Code: `community_chat/wrapped.py` (rules), `wrapped_views.py` (member and
  admin endpoints), `wrapped_public.py` (share page), `wrapped_storage.py`,
  `wrapped_snapshot.py`, `wrapped_models.py`.
- Schema: [`migration-proposals/community-chat-0029-wrapped.md`](migration-proposals/community-chat-0029-wrapped.md).
- Stats: the same numbers as the admin stat sheet in
  [`volunteer-api.md`](volunteer-api.md#admin-mlai-wrapped-stats).

## States

| State | Meaning | Step 1 |
| --- | --- | --- |
| `none` | The member has no Wrapped for the year. No row exists. | Used |
| `matching` | Finding the member in event photos. | Not used yet |
| `needs_photo` | The photo could not be used. The member sends another. | Set by an operator, or when a photo passes its deletion deadline before the video is made |
| `confirm` | The member is asked "Is this you?" and can leave photos out. | Not used yet |
| `queued` | Accepted and waiting to be made. | Used: the state after a successful start |
| `making` | The video is being made. | Set by an operator |
| `ready` | The video can be watched and shared. | Used |
| `needs_attention` | An admin has to look before it can continue. | Set by an operator |
| `failed` | It could not be made. The member can start again. | Set by an operator |
| `withdrawn` | The member deleted their Wrapped. They can start again. | Used |

Clients must treat any state they do not know as a working state: show the
progress label and keep polling. `working` and `poll_after_seconds` in the
status object say the same thing without a list of states in the client.

## Member endpoints

Base path `https://api.mlai.au/api/v1/community-chat/wrapped/`. They use the
member's MLAI Chat account session, like the other account endpoints: a bearer
access token in the desktop and phone apps, or the HttpOnly session cookie plus
`X-MLAI-Public-Key` in the browser (cookie writes also need a trusted `Origin`).
Only approved members are accepted. Every response carries
`Cache-Control: no-store`.

| Call | Purpose |
| --- | --- |
| `GET wrapped/` | The status object |
| `POST wrapped/start/` | Opt in with a photo and the consent ticks. Also sends another photo from `needs_photo` |
| `POST wrapped/confirm/` | Which candidates are the member and which photos to leave out. Reserved for step 2 |
| `POST wrapped/share/` | Turn the public link on or off |
| `DELETE wrapped/` | Withdraw and delete |
| `GET wrapped/photos/<n>/` | Thumbnail bytes for the confirm grid. Reserved for step 2 |

Every member endpoint except `photos/<n>/` answers with the status object.

A member can always see their status, turn sharing off and withdraw, whatever
the master switch, the audience or `COMMUNITY_CHAT_WRAPPED_YEAR` says. The
rollout gates opting in and turning sharing on, and the two calls reserved for
step 2 (`confirm/` and `photos/<n>/`).

When the member has no live request for the current Wrapped year, `GET`,
`share/` with `{"public": false}` and `DELETE` act on their newest live request
from an earlier year, so last year's public link can still be switched off or
deleted after the year moves on. `start/` and `share/` with `{"public": true}`
only ever act on the current year. A member who opts in for the new year while
last year's request is still live sees the new request; withdrawing it brings
last year's back into reach.

### The status object

```json
{
  "available": true,
  "year": 2026,
  "state": "ready",
  "working": false,
  "poll_after_seconds": null,
  "progress_label": "Your Wrapped is ready.",
  "name": "Ada Lovelace",
  "character": true,
  "consent": {
    "version": "wrapped-2026-pilot-1",
    "title": "Make my MLAI Wrapped",
    "items": [
      {
        "key": "photo_match",
        "required": true,
        "text": "Use my photo to find me in MLAI event photos from 2026 and make my Wrapped video. My photo is deleted once the video is made."
      },
      {
        "key": "pixel_character",
        "required": false,
        "text": "Optional: also turn me into a pixel character. This sends my photo to OpenAI to draw it."
      }
    ],
    "notice": "Your video is private until you share it. It can include group photos from MLAI events. The MLAI team can see it to help you. You can delete it at any time."
  },
  "photo": {
    "content_types": ["image/jpeg", "image/png"],
    "max_bytes": 8388608,
    "max_dimension": 2048,
    "attempts": 1,
    "max_attempts": 3
  },
  "stats": [
    {"label": "Roo points earned", "value": "120"},
    {"label": "Volunteer hours (est.)", "value": "12.5"},
    {"label": "Rank", "value": "Prompt Heckler"}
  ],
  "badges": [
    {"id": "events.first-checkin", "name": "First Check-in", "awarded_on": "2026-11-20"}
  ],
  "candidates": [],
  "photos": [],
  "video": {
    "url": "https://storage.googleapis.com/...",
    "download_url": "https://storage.googleapis.com/...",
    "poster_url": "https://storage.googleapis.com/...",
    "content_type": "video/mp4",
    "size_bytes": 14200311,
    "filename": "mlai-wrapped-2026.mp4",
    "expires_at": "2026-12-23T03:15:00Z"
  },
  "share": {
    "public": true,
    "url": "https://chat.mlai.au/wrapped/4mN0c1kq2Zx8Wb7R",
    "caption": "My MLAI Wrapped 2026 is here. Make your own with MLAI."
  },
  "failure": null,
  "requested_at": "2026-12-23T01:02:03Z",
  "updated_at": "2026-12-23T02:58:10Z"
}
```

| Field | Notes |
| --- | --- |
| `available` | Whether the member may opt in and turn sharing on. `false` when Wrapped is switched off or the member is not in the current rollout; `start/` and turning sharing on then answer `404 wrapped_unavailable`. Every other field is still present. When `state` is `none` or `withdrawn` the client hides the card. For any other state the client keeps showing the member's existing Wrapped with its "stop sharing" and "delete" controls, which always work. |
| `year` | The year of the request this status describes. With no live request, the Wrapped year the backend is serving. |
| `state` | One of the states above. |
| `working` | `true` for `matching`, `queued`, `making` and `needs_attention`. Poll while it is `true`. |
| `poll_after_seconds` | How long to wait before the next `GET`: `5` for `matching` and `making`, `30` for `queued` and `needs_attention`, otherwise `null`. |
| `progress_label` | A sentence to show under the card for the current state. Empty for `none` and `withdrawn`. |
| `name` | The name that appears on the video. It is the member's MLAI Chat profile name, or their account name when the profile has none, at opt-in and cannot be edited here. Empty before opt-in and after withdrawal. |
| `character` | Whether the pixel-character consent is in force for this request. |
| `consent` | The wording to show, and its version. Send `version` back with `start/`. |
| `photo` | Upload limits. `attempts` counts photos sent for this request. |
| `stats` | The member's numbers as they were at opt-in, in display order. Zero and unknown values are left out. Empty before opt-in and after withdrawal. |
| `badges` | Badges earned in the year that other members can see, newest first. `id` matches the badge art file name in the apps. Empty unless the member's profile is published. |
| `candidates`, `photos` | Reserved for the `confirm` state in step 2. Always empty arrays in step 1. |
| `video` | Only when `state` is `ready`, otherwise `null`. The links are signed and expire at `expires_at` (15 minutes); fetch the status again for fresh ones. `download_url` is the same file served as an attachment named `filename`. |
| `share.public` | Whether anyone with the link can watch. |
| `share.url` | The public share page, or `null` while sharing is off. |
| `share.caption` | Suggested post text for share buttons. |
| `failure` | `null`, or `{"code": "...", "message": "..."}` for `needs_photo`, `needs_attention` and `failed`. `message` is written for the member. Codes: `photo_unusable`, `photo_expired`, `not_found_in_photos`, `could_not_make`, or an operator's own code. |
| `requested_at`, `updated_at` | `null` in state `none`. |

### `GET wrapped/`

Always `200` with the status object. Poll it while `working` is `true`.

### `POST wrapped/start/`

`multipart/form-data`:

| Field | Value |
| --- | --- |
| `photo` | One JPEG or PNG of the member, resized by the client to at most 2048 pixels on the long side, at most 8 MiB |
| `consent_version` | `consent.version` from the status object |
| `consent_photo_match` | `true`. Required |
| `consent_pixel_character` | `true` or `false`. Optional, default `false` |

Allowed from `none`, `withdrawn`, `failed` and `needs_photo`. From `needs_photo`
it replaces the photo on the same request and uses one more attempt, unless
the earlier photo was only deleted at its deadline (`photo_expired`), which
does not count. From `failed` the request starts again with a first attempt and
a new stats snapshot. Answers `201` with the status object, whose state is
`queued` in step 1.

The backend records each consent choice with the wording version, the time and
the client platform, stores the photo privately, snapshots the member's stats
and visible badges, and alerts the admins.

### `POST wrapped/confirm/`

JSON `{"people": ["<candidate id>"], "exclude_photos": ["<photo id>"]}`. Allowed
only from `confirm`, which step 1 never reaches, so today it validates the body
and answers `409 wrong_state` (`404 wrapped_unavailable` outside the rollout).

### `POST wrapped/share/`

JSON `{"public": true}` or `{"public": false}`. Allowed only from `ready`.
Answers `200` with the status object. Turning sharing off works when Wrapped is
switched off, when the member has left the rollout and for a request from an
earlier year. Turning it on needs the rollout and a request for the current
year.

Turning sharing on creates the link. Turning it off removes it: the share page,
poster and video answer "not found" at once. Turning it on again creates a new
link, so the old one stays dead. A link card that LinkedIn or X already built
can stay visible for some days, and a video file the member already posted
cannot be recalled. Say so beside the switch.

### `DELETE wrapped/`

Withdraws and deletes: the photo, the video, the poster, the stats snapshot and
the public link. Both consents are recorded as withdrawn. Answers `200` with
the status object in state `withdrawn` (or `none` when there was nothing to
delete). The member can start again. It works when Wrapped is switched off and
for a request from an earlier year.

### `GET wrapped/photos/<n>/`

Reserved for the confirm grid in step 2. Answers `404 photo_not_found` in
step 1 (`404 wrapped_unavailable` outside the rollout).

### Errors

Errors are JSON `{"error": "<code>", "detail": "<sentence for the member>"}`.
Authentication failures and throttling (`429`) use the standard account-API
bodies.

| Status | `error` | When |
| --- | --- | --- |
| 404 | `wrapped_unavailable` | Opting in, turning sharing on, `confirm/` or `photos/<n>/` while Wrapped is off, or the member is not in the rollout |
| 400 | `consent_required` | `consent_photo_match` was not `true` |
| 409 | `consent_version_changed` | `consent_version` is not the current wording. The body also carries `consent`; show it and ask again |
| 400 | `photo_required` | No `photo` file |
| 400 | `photo_invalid` | Not a readable JPEG or PNG, larger than 4096 pixels on a side, or smaller than 64 |
| 413 | `photo_too_large` | More than 8 MiB |
| 409 | `photo_attempts_exhausted` | Three photos were already sent for this request and none could be used. Offer "ask the team" |
| 409 | `wrong_state` | The call is not allowed in the current state. The body also carries `state` |
| 400 | `invalid_request` | A malformed body |
| 404 | `photo_not_found` | `photos/<n>/` in step 1 |
| 503 | `storage_unavailable` | Private storage could not be reached. Retry |

### Limits

Reads share the `community_chat_wrapped` throttle (`COMMUNITY_CHAT_WRAPPED_RATE`,
default 120 a minute per account). `start/`, `confirm/`, `share/` and `DELETE`
share `community_chat_wrapped_write` (`COMMUNITY_CHAT_WRAPPED_WRITE_RATE`,
default 20 an hour per account).

## Public share page

No sign-in. The public address is
`<COMMUNITY_CHAT_WRAPPED_SHARE_BASE_URL>/wrapped/<code>`, by default
`https://chat.mlai.au/wrapped/<code>`. The backend serves the routes at its own
root, so the chat deployment needs one proxy rule that passes `/wrapped/*` to
the backend. The proxy must send a `Host` the backend allows (`api.mlai.au`, or
add the chat host to `ALLOWED_HOSTS`) and must pass the backend's response
headers through, because the page sets its own content security policy.

| Route | Answer |
| --- | --- |
| `GET /wrapped/<code>` (with or without a trailing slash) | The share page |
| `GET /wrapped/<code>/poster.jpg` | The poster image |
| `GET /wrapped/<code>/video.mp4` | `302` to a signed link to the video that lasts 15 minutes |
| `GET /wrapped/<code>/embed` | A bare player, used by X's player card |
| `GET /wrapped/<code>/make` | Counts the press, then `302` to `COMMUNITY_CHAT_WRAPPED_INVITE_URL` |
| `GET`, `POST /wrapped/<code>/report` | "Report this video" confirmation; the `POST` alerts the admins |
| `GET /wrapped/share.css` | The page's stylesheet |

Every route answers `404` unless the request is `ready` and the member has
sharing on. The page is marked `noindex`.

The page shows the video, "{First name}'s MLAI Wrapped {year}", one line about
MLAI, a "Make your own MLAI Wrapped" button, a link for members to open MLAI
Chat, and a small "Report this video" link. It uses no scripts.

Preview tags: `og:title`, `og:description`, `og:url`, `og:site_name`,
`og:type` `video.other`, `og:image` (the poster, with its width and height
when the operator declared them), `og:video`, `og:video:secure_url` and
`og:video:type`, plus `twitter:title`, `twitter:description` and
`twitter:image`. LinkedIn builds its card from the `og:` tags and ignores
`og:video`.

`twitter:card` is `summary_large_image` by default, which X shows as a large
poster card. X only shows a player card for sites it has approved, and shows no
card at all for a player tag from a site it has not. Once X has approved the
share domain, set `COMMUNITY_CHAT_WRAPPED_X_PLAYER_CARD_ENABLED=true`: the page
then sends `twitter:card` `player` with `twitter:player` (the `embed` route),
its width and height, and `twitter:player:stream`.

The page counts views and "Make your own" presses on the request, so the
committee can see whether sharing brings people in. A report raises one admin
alert per shared video per hour at most.

## Admin endpoints

Base path `https://api.mlai.au/api/v1/community-chat/admin/wrapped/`. They use
the MLAI Chat Admin gate (an MLAI admin on their own verified device
installation) and additionally need the `admin` role or a superuser.
Everyone else gets `403 not_authorised`. An unknown request ID
answers `404 not_found`, and a malformed body or query `400 invalid_request`.
Every action is written to the request's event history.

| Call | Purpose |
| --- | --- |
| `GET admin/wrapped/?state=queued&year=2026&limit=50&after=<id>` | List requests, oldest first within a state |
| `GET admin/wrapped/<id>/` | One request with its event history |
| `GET admin/wrapped/<id>/selfie/` | A signed link to the member's photo that lasts 5 minutes |
| `POST admin/wrapped/<id>/upload/` | Declare a finished video and poster; returns signed upload links |
| `POST admin/wrapped/<id>/upload/complete/` | Verify the uploaded files and make the request `ready` |
| `POST admin/wrapped/<id>/state/` | Mark `making`, `needs_photo`, `needs_attention`, `failed` or back to `queued`; `failed` also takes down a ready video |

### The admin request object

```json
{
  "id": "0d1c6f2e-6f0e-4e0f-9d0b-0a6f5f1f2a11",
  "year": 2026,
  "state": "queued",
  "name": "Ada Lovelace",
  "profile_id": "8a0f2f2e-52f0-4b63-9d0c-6c3a4a0f8f11",
  "character": true,
  "consent_version": "wrapped-2026-pilot-1",
  "attempts": 1,
  "selfie": {
    "available": true,
    "content_type": "image/jpeg",
    "size_bytes": 412345,
    "delete_by": "2026-12-24T01:02:03Z"
  },
  "stats": {
    "year": 2026,
    "as_of": "2026-12-23T01:02:03Z",
    "columns": {"Roo points earned": "120", "Rank": "Prompt Heckler"}
  },
  "badges": [{"id": "events.first-checkin", "name": "First Check-in", "awarded_on": "2026-11-20"}],
  "has_video": false,
  "share": {"public": false, "views": 0, "invite_clicks": 0, "reports": 0},
  "failure": null,
  "requested_at": "2026-12-23T01:02:03Z",
  "updated_at": "2026-12-23T01:02:03Z",
  "ready_at": null
}
```

`stats.columns` uses the stat sheet's column headings, with empty values left
out, so the renderer reads it like one row of the CSV. `stats` is `null` until
the snapshot has been taken; the worker retries a failed snapshot.

- **List**: `{"requests": [...], "counts": {"queued": 3, "ready": 12}, "next_after": null}`.
  Pass `next_after` as `after` to read the next page.
  `state` is optional and repeatable; `year` defaults to the current Wrapped
  year; `limit` is 1 to 100.
- **One request**: `{"request": {...}, "events": [{"kind": "started", "at": "...", "actor": "member", "detail": {}}]}`.
- **Selfie**: `{"url": "...", "expires_at": "...", "content_type": "image/jpeg", "size_bytes": 412345, "delete_by": "..."}`,
  or `404 selfie_unavailable` once the photo has been deleted or its
  `delete_by` deadline has passed, even if the worker has not removed the
  file yet. The link never outlasts `delete_by`, and `selfie.available` in
  the request object turns `false` at the same moment.
- **Upload**: body
  `{"video": {"size_bytes": 14200311, "content_type": "video/mp4", "width": 1920, "height": 1080}, "poster": {"size_bytes": 181000, "content_type": "image/jpeg", "width": 1200, "height": 630}}`.
  `width` and `height` are optional. The video must be `video/mp4` of at most
  200 MiB and the poster `image/jpeg` of at most 5 MiB. Answers
  `{"upload": "<token>", "video": {"upload_method": "PUT", "upload_url": "...", "upload_headers": {...}, "expires_at": "..."}, "poster": {...}}`.
  Send each file with one `PUT` to its `upload_url` with exactly the
  `upload_headers`. The links last 15 minutes and accept only the declared
  size and type.
- **Complete**: body `{"upload": "<token>"}`. The backend checks both objects
  exist with the declared size and type and start like an MP4 and a JPEG, then
  sets `ready`, deletes the member's photo and answers `{"request": {...}}`.
  `409 upload_incomplete` when a file is missing or does not match. Allowed
  in every state except `withdrawn`; on a `ready` request it replaces the
  video and keeps the share link.
- **State**: body `{"state": "failed", "code": "could_not_make", "message": "We couldn't find enough photos of you this year."}`.
  `code` and `message` are optional; `message` is shown to the member, at most
  300 characters. `needs_photo` and `failed` delete the current photo. On a
  `ready` request only `failed` is allowed: it takes the video down by deleting
  the video and poster and ending the share link, and the member may then
  start again. Never allowed on a `withdrawn` request (`409 wrong_state`).

### Operator runbook for step 1

1. List `?state=queued`. Each new request also raises an admin alert.
2. `POST state/` with `making`, fetch the photo with `selfie/`, and make the
   video with the local scripts. Use `stats.columns`, `badges` and `character`
   from the request. Leave out the "made from these photos" card.
3. `POST upload/`, `PUT` the two files, `POST upload/complete/`.
4. Delete the local copy of the member's photo.

To remove a shared video after a report, `POST state/` with `failed` and a
`message` for the member.

A photo is deleted when the video is ready, and in any case
`COMMUNITY_CHAT_WRAPPED_SELFIE_RETENTION_HOURS` (24) after the member sent it.
`selfie.delete_by` is that deadline. A request still waiting at the deadline
moves to `needs_photo` with `photo_expired`, and the member is asked for the
photo again.

## Rollout

| Setting | Default | Meaning |
| --- | --- | --- |
| `COMMUNITY_CHAT_WRAPPED_ENABLED` | `false` | Master switch. Off refuses opt-in and turning sharing on (`available: false`). Status, turning sharing off, withdrawal, the share page and cleanup keep working, so switching off never strands a member's data or a public link |
| `COMMUNITY_CHAT_WRAPPED_AUDIENCE` | `pilot` | `allowlist`: only `COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS`. `pilot`: the allowlist, MLAI admins and committee, and volunteers. `members`: every approved member |
| `COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS` | empty | Comma-separated account IDs that are always in the rollout |
| `COMMUNITY_CHAT_WRAPPED_YEAR` | `2026` | The year members opt in for. Do not move it from `2026` until year rollover has been designed (see below) |
| `COMMUNITY_CHAT_WRAPPED_ALERT_CHANNEL` | empty | Slack channel ID for admin alerts. While it is empty every alert stays owed and is sent by the worker once a channel is set |
| `COMMUNITY_CHAT_WRAPPED_SHARE_BASE_URL` | `COMMUNITY_CHAT_FRONTEND_URL` | Public origin of the share page |
| `COMMUNITY_CHAT_WRAPPED_INVITE_URL` | `https://mlai.au/community` | Where "Make your own" goes |
| `COMMUNITY_CHAT_WRAPPED_SELFIE_RETENTION_HOURS` | `24` | Longest a photo is kept. Changing it changes what the consent wording promises |
| `COMMUNITY_CHAT_WRAPPED_X_PLAYER_CARD_ENABLED` | `false` | Send X's player card tags instead of the large image card |

Set `COMMUNITY_CHAT_WRAPPED_ALERT_CHANNEL` before turning
`COMMUNITY_CHAT_WRAPPED_ENABLED` on. Without a channel no admin hears about a
new request; `process_wrapped --status` then shows the unsent alerts as
`alerts_owed`.

Do not move `COMMUNITY_CHAT_WRAPPED_YEAR` from `2026` until year rollover has
been designed. After it moves, a member who kept an earlier year's Wrapped
sees that request as their status, with nothing telling the client that they
can opt in for the new year. Once they do opt in for the new year, the earlier
year's public link cannot be switched off or deleted unless they first delete
the new year's Wrapped.

A volunteer, for the pilot, is a member with an approved volunteer recognition
or a recorded volunteer check-in. A member who already has a request keeps
access to it (status, sharing and withdrawal) when the audience narrows.

The consent wording in `community_chat/wrapped.py` (`CONSENT_VERSION`) is the
draft approved for the committee and volunteer pilot. It needs a legal check
before `COMMUNITY_CHAT_WRAPPED_AUDIENCE` is set to `members`. Change the
version whenever the wording changes.

### Worker

`python manage.py process_wrapped` runs one pass: it delivers admin alerts that
are still owed, takes missing stats snapshots, deletes photos past their
deadline, and empties storage that a withdrawal, an account deletion or an
operator's change could not empty at once. In production
it runs as the `wrapped-worker` service (Compose profile `wrapped`) every 30
seconds. `--status` prints counts only: requests per state, `alerts_owed`,
`snapshots_missing`, `holding_media` (requests that still hold a photo, a
video or a poster), `photos_past_deadline`, `cleanup_due` (storage removals
the next pass will try) and `cleanup_pending` (every storage removal still
scheduled, including retries and orphan checks that are not due yet).

`deploy.sh` starts the worker when `COMMUNITY_CHAT_WRAPPED_ENABLED` or
`COMMUNITY_CHAT_WRAPPED_WORKER_ENABLED` is `true`. After switching Wrapped
off, keep `COMMUNITY_CHAT_WRAPPED_WORKER_ENABLED=true` until
`process_wrapped --status` shows `holding_media`, `photos_past_deadline` and
`cleanup_pending` all at zero. `cleanup_due` alone is not enough: a removal
that failed is retried five minutes later, and until then it is pending but
not due while the files are still in storage. While any request still holds
media, a later withdrawal or account deletion can leave storage for the worker
to empty, and photos already stored must still be deleted on time.

### Privacy rules the code keeps

- The photo is stored privately under `wrapped/<request id>/`, never under a
  public address, and is only reachable through a 5-minute signed link issued
  to an operator. Each issue is recorded.
- Two consents are recorded separately (`wrapped_photo_match`,
  `wrapped_pixel_character`) as `CommunityMemberConsent` rows with the wording
  version, the time and the client platform. A choice not made is never
  recorded as permission.
- Badges and badge-derived stats follow the stricter sharing rule of the stat
  sheet: only for a published profile, and only badges other members can see.
- Deleting the account, or its Chat profile, removes the request and empties
  its storage as soon as the deletion commits. If storage cannot be reached,
  the removal stays scheduled and the worker retries it.
