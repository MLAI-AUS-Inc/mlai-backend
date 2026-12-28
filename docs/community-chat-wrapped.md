# MLAI Wrapped self-serve API

MLAI Wrapped is a member's year-in-review video. A member opts in on their MLAI
Chat profile, uploads one photo of themselves, and later watches and shares the
finished video. This page is the contract for the MLAI Chat desktop, browser and
mobile clients, for the operator who makes the videos, and for the public share
page.

A video is made one of two ways, called the request's maker:

- **Operator** (step 1): an operator makes each video by hand and uploads it
  through the admin endpoints.
- **media-intel** (step 2): while `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED`
  is on, a new request is made by media-intel's automatic Wrapped show, with
  the member confirming who they are and which photos to use. See
  [Made by media-intel](#made-by-media-intel).

A request keeps the maker it started with. The member endpoints and states are
the same for both; the fields only a media-intel request fills are marked
below.

- Code: `community_chat/wrapped.py` (rules), `wrapped_media_intel.py` (the
  media-intel maker), `media_intel_shows.py` (media-intel's show tools),
  `wrapped_views.py` (member and admin endpoints), `wrapped_public.py` (share
  page), `wrapped_storage.py`, `wrapped_snapshot.py`, `wrapped_models.py`.
- Schema: [`migration-proposals/community-chat-0029-wrapped.md`](migration-proposals/community-chat-0029-wrapped.md),
  and for the media-intel maker
  [`migration-proposals/community-chat-0031-wrapped-media-intel.md`](migration-proposals/community-chat-0031-wrapped-media-intel.md).
- Stats: the same numbers as the admin stat sheet in
  [`volunteer-api.md`](volunteer-api.md#admin-mlai-wrapped-stats).

## States

| State | Meaning | Operator maker | media-intel maker |
| --- | --- | --- | --- |
| `none` | The member has no Wrapped for the year. No row exists. | Used | Used |
| `matching` | Finding the member in event photos. | Not used | The state after a successful start, until media-intel has the photo |
| `needs_photo` | The photo could not be used. The member sends another. | Set by an operator, or when a photo passes its deletion deadline before the video is made | The photo shows no usable face or matched nobody; also at the deadline |
| `confirm` | The member is asked "Is this you?" and can leave photos out. | Not used | Two steps, `confirm_step` `people` then `photos` |
| `queued` | Accepted and waiting to be made. | The state after a successful start | After the member says "make it"; `queue` says where it is |
| `making` | The video is being made. | Set by an operator | Being drawn, rendered or stored, then copied to the backend |
| `ready` | The video can be watched and shared. | Used | Used |
| `needs_attention` | An admin has to look before it can continue. | Set by an operator | A weak match, a claimed person, or media-intel refusing to start |
| `failed` | It could not be made. The member can start again. | Set by an operator | media-intel could not make it |
| `withdrawn` | The member deleted their Wrapped. They can start again. | Used | Used |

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
| `POST wrapped/start/` | Opt in with a photo and the consent ticks. Also sends another photo from `needs_photo` (and, for media-intel, a clearer one from `needs_attention` with `weak_match`) |
| `POST wrapped/confirm/` | Which candidates are the member, which photos to leave out, and "make it". media-intel requests only |
| `POST wrapped/share/` | Turn the public link on or off |
| `DELETE wrapped/` | Withdraw and delete |
| `GET wrapped/photos/<n>/` | Thumbnail bytes for the confirm step. media-intel requests only |

Every member endpoint except `photos/<n>/` answers with the status object.

A member can always see their status, turn sharing off and withdraw, whatever
the master switch, the audience or `COMMUNITY_CHAT_WRAPPED_YEAR` says. The
rollout gates opting in and turning sharing on, and the confirm step
(`confirm/` and `photos/<n>/`).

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
  "excluded_photos": [],
  "confirm_step": null,
  "queue": null,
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
| `working` | `true` for `matching`, `queued`, `making` and `needs_attention`. Poll while it is `true`. `confirm` is not working: the request waits for the member. |
| `poll_after_seconds` | How long to wait before the next `GET`: `5` for `matching` and `making`, `30` for `queued` and `needs_attention`, otherwise `null`. |
| `progress_label` | A sentence to show under the card for the current state. Empty for `none` and `withdrawn`. For media-intel requests it also names the confirm step, the queue place and wait, and the making stage ("Drawing your character…", "Making your video…", "Almost done…"). |
| `name` | The name that appears on the video. It is the member's MLAI Chat profile name, or their account name when the profile has none, at opt-in and cannot be edited here. Empty before opt-in and after withdrawal. |
| `character` | Whether the pixel-character consent is in force for this request. |
| `consent` | The wording to show, and its version. Send `version` back with `start/`. |
| `photo` | Upload limits. `attempts` counts photos sent for this request. |
| `stats` | The member's numbers as they were at opt-in, in display order. Zero and unknown values are left out. Empty before opt-in and after withdrawal. |
| `badges` | Badges earned in the year that other members can see, newest first. `id` matches the badge art file name in the apps. Empty unless the member's profile is published. |
| `confirm_step` | media-intel requests in `confirm` only: `"people"` ("Is this you?", `candidates` filled) or `"photos"` (the planned photos, `photos` filled). Otherwise `null`. |
| `candidates` | When `confirm_step` is `people`: who the photo looks like, strongest first, as `{"id", "band", "chosen", "faces": [{"number": n}]}`. `band` is `strong` or `possible`. One person can appear as several candidates; let the member tick every one that is them. `faces` are up to three sample faces; fetch each with `GET wrapped/photos/<number>/`. No names are given. Otherwise `[]`. |
| `photos` | When `confirm_step` is `photos`: the photos the video will use, in order, as `{"id", "number", "event", "date", "shot"}`. `event` and `date` name the event the photo is from; `shot` is `solo`, `group` or empty. Fetch the picture with `GET wrapped/photos/<number>/`. Otherwise `[]`. |
| `excluded_photos` | When `confirm_step` is `photos`: the `id`s the member has left out so far. They are not in `photos` and have no picture. Otherwise `[]`. |
| `queue` | media-intel requests in `queued` (and in `making` while a retry waits its turn): `{"position", "ahead", "estimated_start_seconds", "estimated_ready_seconds"}`. `position` 1 is next; videos are made one at a time across MLAI. The estimates are media-intel's own, from how long recent videos took; any may be `null`. `progress_label` then says the place and the wait in minutes. Otherwise `null`. |
| `video` | Only when `state` is `ready`, otherwise `null`. The links are signed and expire at `expires_at` (15 minutes); fetch the status again for fresh ones. `download_url` is the same file served as an attachment named `filename`. |
| `share.public` | Whether anyone with the link can watch. |
| `share.url` | The public share page, or `null` while sharing is off. |
| `share.caption` | Suggested post text for share buttons. |
| `failure` | `null`, or `{"code": "...", "message": "..."}` for `needs_photo`, `needs_attention` and `failed`. `message` is written for the member. Codes: `photo_unusable`, `photo_expired`, `not_found_in_photos`, `could_not_make`, or an operator's own code; for media-intel requests also `weak_match` (send a clearer photo, or wait for the team), `claimed` (wait for the team) and `could_not_start` (wait for the team). |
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
a new stats snapshot, with whichever maker is switched on now. Answers `201`
with the status object: `queued` for the operator maker; for media-intel the
state media-intel answered with (usually `confirm` or `needs_photo`), or
`matching` when media-intel could not be reached and the worker will send the
photo shortly. A media-intel request in `needs_attention` with `weak_match`
also accepts a clearer photo, counted as one more attempt.

The backend records each consent choice with the wording version, the time and
the client platform, stores the photo privately and snapshots the member's
stats and visible badges. For the operator maker it alerts the admins; for
media-intel it hands the photo on and deletes its own copy.

### `POST wrapped/confirm/`

JSON `{"people": ["<candidate id>"], "exclude_photos": ["<photo id>"], "make": false}`.
Allowed only from `confirm` on a media-intel request (`409 wrong_state`
otherwise, and always for the operator maker; `404 wrapped_unavailable`
outside the rollout). Answers `200` with the status object.

- **`confirm_step` `people`**: `people` is required, the `id`s of every
  candidate that is the member. `exclude_photos` must be empty and `make`
  false. The answer moves to `confirm_step` `photos`.
- **`confirm_step` `photos`**: `exclude_photos` is the whole list of photo
  `id`s to leave out, so sending a shorter list puts photos back. `people` may
  be left out; a different list chooses again and plans new photos. `make`
  `true` queues the video with the photos the member saw, less the ones in
  `exclude_photos`. If the photos changed meanwhile nothing is queued: the
  answer stays in `photos` with the new list and a `progress_label` asking the
  member to check again before sending `make` again.

A member who gave the pixel-character consent gets a drawn character, paid
for only up to media-intel's own estimate. If media-intel will not draw it the
stock character is used and the video is still made.

| Status | `error` | When |
| --- | --- | --- |
| 400 | `invalid_request` | A malformed body, an `id` that was not offered, or `make` in the `people` step |
| 409 | `confirm_refused` | media-intel did not accept the answer; read the status again and retry |
| 503 | `maker_unavailable` | media-intel could not be reached; retry |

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

The bytes of one picture on the member's current confirm screen: a face in
`candidates` or a photo in `photos`, by its `number`. `Content-Type` is
`image/jpeg`, `image/png` or `image/webp`. The backend fetches it from
media-intel for the member, so the client only ever talks to the backend. A
number keeps its picture for the life of the request and is never reused.

Answers `404 photo_not_found` for a number that is not on the current screen,
outside `confirm`, and for every operator request (`404 wrapped_unavailable`
outside the rollout), and `503 maker_unavailable` when media-intel could not
be reached. Reads count against the `community_chat_wrapped` throttle.

### Errors

Errors are JSON `{"error": "<code>", "detail": "<sentence for the member>"}`.
Authentication failures and throttling (`429`) use the standard account-API
bodies.

| Status | `error` | When |
| --- | --- | --- |
| 404 | `wrapped_unavailable` | Opting in, turning sharing on, `confirm/` or `photos/<n>/` while Wrapped is off, or the member is not in the rollout |
| 409 | `confirm_refused` | `confirm/`: media-intel did not accept the answer |
| 503 | `maker_unavailable` | `confirm/` or `photos/<n>/`: media-intel could not be reached |
| 400 | `consent_required` | `consent_photo_match` was not `true` |
| 409 | `consent_version_changed` | `consent_version` is not the current wording. The body also carries `consent`; show it and ask again |
| 400 | `photo_required` | No `photo` file |
| 400 | `photo_invalid` | Not a readable JPEG or PNG, larger than 4096 pixels on a side, or smaller than 64 |
| 413 | `photo_too_large` | More than 8 MiB |
| 409 | `photo_attempts_exhausted` | Three photos were already sent for this request and none could be used. Offer "ask the team" |
| 409 | `wrong_state` | The call is not allowed in the current state. The body also carries `state` |
| 400 | `invalid_request` | A malformed body |
| 404 | `photo_not_found` | `photos/<n>/` for a picture that is not on the member's current confirm screen |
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

While a media-intel show is live for a request, operators leave it to
media-intel: `upload/` and every `state/` except `failed` answer
`409 made_by_media_intel`. `failed` stops it: the show is withdrawn in
media-intel and the request fails. Once no show is live (after a refused
start, say) the operator endpoints work as for the operator maker.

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
  "maker": "operator",
  "show": null,
  "share": {"public": false, "views": 0, "invite_clicks": 0, "reports": 0},
  "failure": null,
  "requested_at": "2026-12-23T01:02:03Z",
  "updated_at": "2026-12-23T01:02:03Z",
  "ready_at": null
}
```

`maker` is `operator` or `media_intel`. `show` is `null`, or for a live
media-intel show `{"id": "<media-intel show id>", "state": "<media-intel state>", "reason": "..."}`;
an owner finds it in media-intel under Wrapped → Automatic shows.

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
| `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED` | `false` | New requests, and failed ones started again, are made by media-intel instead of the operator. Needs `MEDIA_INTEL_BASE_URL`, `MEDIA_INTEL_WORKSPACE_ID` and `MEDIA_INTEL_ACCESS_TOKEN`, the worker, and the media-intel contract in [Before turning it on](#before-turning-it-on) deployed first. A request keeps its maker when this changes, and the worker keeps following media-intel requests after it is turned off |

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
deadline, sends media-intel the photos it has not taken yet, reads media-intel
shows that are due and copies finished videos, and empties storage (and
withdraws media-intel shows) that a withdrawal, an account deletion or an
operator's change could not clean up at once. In production
it runs as the `wrapped-worker` service (Compose profile `wrapped`) every 30
seconds. `--status` prints counts only: requests per state, `alerts_owed`,
`snapshots_missing`, `holding_media` (requests that still hold a photo, a
video or a poster), `photos_past_deadline`, `cleanup_due` (storage removals
the next pass will try) and `cleanup_pending` (every storage removal still
scheduled, including retries and orphan checks that are not due yet),
`shows_live` (requests with a show in media-intel), `shows_due` (shows the
next pass reads), `photos_to_send` (media-intel requests whose photo
media-intel has not taken yet) and `shows_to_withdraw` (withdrawals media-intel
has not confirmed; part of `cleanup_pending`).

`deploy.sh` starts the worker when `COMMUNITY_CHAT_WRAPPED_ENABLED` or
`COMMUNITY_CHAT_WRAPPED_WORKER_ENABLED` is `true`. After switching Wrapped
off, keep `COMMUNITY_CHAT_WRAPPED_WORKER_ENABLED=true` until
`process_wrapped --status` shows `holding_media`, `photos_past_deadline` and
`cleanup_pending` all at zero. `cleanup_due` alone is not enough: a removal
that failed is retried five minutes later, and until then it is pending but
not due while the files are still in storage. While any request still holds
media, a later withdrawal or account deletion can leave storage for the worker
to empty, and photos already stored must still be deleted on time.

## Made by media-intel

With `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED` on, the backend drives
media-intel's four show tools over the same channel and access token as the
stat sheet (`community_chat/media_intel_shows.py`). The tools and their states
are media-intel's `specs/036-wrapped-show-job/spec.md`.

1. **Photo.** `start/` stores the photo as usual. Straight away, and from the
   worker until it gets through, the backend opens a face query
   (`find_person_by_photo`), sends the photo to its one-time upload address
   and calls `start_wrapped_show` with the member's display name, year, stats
   (the stat sheet's headings, with `Level` and `Rank` as the level-up),
   shareable badges, the pixel-character consent as `photo_consent`, the
   request id as `external_ref`, and `photo_expires_at`: the member's own
   deadline for the photo (when they sent it plus
   `COMMUNITY_CHAT_WRAPPED_SELFIE_RETENTION_HOURS`), never a fresh one, so a
   photo that waited here while media-intel was unreachable does not get
   another day there. Another photo goes to the same show, with its own
   deadline. Once media-intel has the photo the backend's copy is deleted.
2. **Confirm.** The show's candidates and planned photos come back to the
   member through `confirm/` and `photos/<n>/`. Their answers go to
   `confirm_wrapped_show`. A drawn character is paid for only up to
   media-intel's own estimate (`max_cost_usd`); otherwise the stock character
   is used. Nothing here sets an image budget or limit.
3. **Making.** The worker reads the show (`get_wrapped_show`): every minute
   while queued, every 30 seconds while being made, every 2 minutes while an
   owner is needed, every 10 minutes while the member is confirming. When it
   is made, the worker copies the video and poster into private storage and
   the request becomes `ready`. Their links live 60 seconds, so the show is
   read again for a fresh poster link once a long video download finishes.
   If the photo we were still sending passes its deadline while the request
   already has a show (a clearer photo whose answer never came back), the
   worker keeps reading that show: media-intel may have taken the photo, and
   the request follows the show from there rather than asking again.
4. **Ending.** Withdrawing, deleting the account, an operator marking it
   `failed`, or media-intel failing it withdraws the show in media-intel
   (`withdraw_wrapped_show`), retried by the worker until media-intel
   confirms. A show an owner withdrew in media-intel fails the request. When
   a start may have reached media-intel without its answer reaching the
   backend (a timeout, an error page, an answer it could not read), the
   request remembers that, and its withdrawal names the request
   (`external_ref`) instead of one show, so a show the backend never heard
   of is withdrawn too. While any withdrawal of an earlier show for the
   request (by its id or by the request) is still to be done, no new show is
   started for it, as the new show would share its `external_ref`.

An admin is pulled in (`needs_attention` and a Slack alert) only when the
match is weak, when someone the member says they are is already in another
member's show, or when media-intel refuses to start the show three times in a
row. The first two are decided in media-intel's Wrapped → Automatic shows;
for the third, fix media-intel, then mark the request `needs_photo` so the
member can send their photo again.

### Before turning it on

The backend already relies on three parts of the show contract that
media-intel adds in its own change, which must be deployed before
`COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED` is turned on:

- `start_wrapped_show` takes `photo_expires_at` (RFC 3339) and deletes the
  photo by then, also while a show is queued or being made, while a
  stock-character show carries on.
- `withdraw_wrapped_show` takes `external_ref` in place of `show_id` and
  withdraws every show in the workspace with that reference. No show left
  counts as withdrawn.
- `start_wrapped_show` returns the existing show when it is called again with
  the same `external_ref`, so a retried start does not make a second show.

Then set `MEDIA_INTEL_*`, keep the worker running, and check that
media-intel's workspace has a show pack and approved folders (a start without
them is refused). Turning it off: new requests go to the operator again;
media-intel requests already under way are still followed to the end.

### Privacy rules the code keeps

- The photo is stored privately under `wrapped/<request id>/`, never under a
  public address, and is only reachable through a 5-minute signed link issued
  to an operator. Each issue is recorded.
- For media-intel requests the photo is sent once, to the one-time upload
  address media-intel gives, with the member's own deletion deadline, and the
  backend's copy is deleted as soon as media-intel has it. media-intel is told
  the display name, year, stats, shareable badges and the request id, never
  the account, email or profile.
  Its links (sample faces, photos, the video) are fetched by the backend and
  never given to a client; only `https` links, or links on media-intel's own
  address, are followed, and never through a redirect. Candidates carry no
  names.
- Two consents are recorded separately (`wrapped_photo_match`,
  `wrapped_pixel_character`) as `CommunityMemberConsent` rows with the wording
  version, the time and the client platform. A choice not made is never
  recorded as permission.
- Badges and badge-derived stats follow the stricter sharing rule of the stat
  sheet: only for a published profile, and only badges other members can see.
- Deleting the account, or its Chat profile, removes the request and empties
  its storage as soon as the deletion commits. If storage cannot be reached,
  the removal stays scheduled and the worker retries it.
