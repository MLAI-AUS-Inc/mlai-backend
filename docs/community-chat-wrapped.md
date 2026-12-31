# MLAI Wrapped self-serve API

**Play example** on Community home or the camera page plays a 14-second
illustration with a fictional member, locally bundled artwork and no camera
access. Playing the example on Home makes no API request to start a capture.
From Community home or Profile, **Make my Wrapped** opens a guided camera
check. The camera page tells the member which account will receive the video
and what will happen to their pictures. **Start camera & make my Wrapped**
is the single permission to run the check, send the images and automatically
make a private video. Browser camera permission may also be needed. No image
picker, confirmation form or manual event selection follows. Signup does
not grant permission for Wrapped. The signup camera check stays on device.

The retired standalone upload (`wrapped/start/`) stays refused, including
retries from old clients. **Temporarily**, while
`COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED` is on and the camera check is off, a member can instead
start a Wrapped from one selfie uploaded on the Wrapped screen, with no
camera check (see [Photo upload (temporary)](#photo-upload-temporary)).
With that switch off there is no new video without the camera check.
Historical operator requests retain their own cleanup and admin controls. **Keep the pilot off
until the Australian deployment and immediate disposal have been verified**
as described under Rollout.

- Live camera and consent use `wrapped_capture.py`, `wrapped_vision.py`,
  `static/chat-face/v1/wrapped-*.mjs` and `templates/community_chat/wrapped_camera.html`.
- The temporary photo upload uses `wrapped_upload.py`.
- Which event photos qualify (the year's MLAI events, or only checked-in events for requests under earlier wording) uses `wrapped_attendance.py`.
- Code: `community_chat/wrapped.py` (rules), `wrapped_people.py` (the
  maker: the member's tagged person and their Wrapped cut, see
  [Made from your tagged person](#made-from-your-tagged-person)),
  `wrapped_media_intel.py` (the earlier show maker, kept only to follow and
  withdraw shows already started), `media_intel_shows.py` (media-intel's MCP client),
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
| `matching` | Finding the member in eligible event photos. | Not used | Waiting for an automatic match or checking a pending start |
| `needs_photo` | The photo could not be used. The member can repeat the camera check. | Set by an operator, or when a photo passes its deletion deadline before the video is made | No usable match or no eligible photos |
| `confirm` | Legacy requests only. The member can delete and restart. | Not used | No automatic conversion of past consent |
| `queued` | Accepted and waiting to be made. | The state after a successful start | After the automatic plan checks; `queue` says where it is |
| `making` | The video is being made. | Set by an operator | Being rendered or stored by media-intel, then checked by the backend |
| `ready` | The video can be watched and shared. | Used | Used |
| `needs_attention` | An admin has to look before it can continue. | Set by an operator | A weak match, a claimed person, or media-intel refusing to start |
| `failed` | It could not be made. The member can start again. | Set by an operator | media-intel could not make it |
| `withdrawn` | The member deleted their Wrapped. They can start again. | Used | Used |

A legacy manual request waiting on an unsent new-request alert with no
notification channel appears as `needs_attention` to members. Its progress
label explains that rendering has not started. It remains queued for the
operator and can still be withdrawn. An expired upload that cannot restart also shows an explanation and the delete action, without claiming cleanup has already finished.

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
| `POST wrapped/capture/` | Issue a five-minute camera link. This records no consent |
| `DELETE wrapped/capture/` | Revoke the pending link for this account, returning 204 |
| `POST wrapped/upload/` | Temporary. Start or retry from one uploaded selfie, with no camera check. Returns 201 with the status object |
| `POST wrapped/start/` | Retired. Always returns 410 for authenticated clients |
| `POST wrapped/confirm/` | Retired. Authenticated requests return 410 |
| `POST wrapped/share/` | Turn the public link on or off |
| `DELETE wrapped/` | Withdraw and delete |
| `GET wrapped/photos/<n>/` | Retired. Authenticated requests return 404 |

Status, upload, share and withdrawal return the status object.

A member can always see their status, turn sharing off and withdraw, whatever
the master switch, the audience or `COMMUNITY_CHAT_WRAPPED_YEAR` says. The
rollout gates opting in and turning sharing on.

When the member has no live request for the current Wrapped year, `GET`,
`share/` with `{"public": false}` and `DELETE` act on their newest live request
from an earlier year, so last year's public link can still be switched off or
deleted after the year moves on. `capture/`, `upload/` and `share/` with
`{"public": true}` only ever act on the current year. A member who opts in for the new year while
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
  "character": false,
  "seasonal": true,
  "consent": {
    "version": "wrapped-au-3",
    "title": "Make my Wrapped",
    "items": [
      {
        "key": "photo_match",
        "required": true,
        "text": "Use my camera shots to find me in photos from MLAI events and automatically make my private video."
      }
    ],
    "notice": "The camera check helps us see you’re a real person. We send one shot to our photo matching service. It must confirm it discarded the shot and face measurements. We don’t save camera shots or a face profile in the MLAI database. Your video is private by default. You can delete your Wrapped. Original photos, audit records and shared copies remain."
  },
  "photo": {
    "live_capture": false,
    "upload": true,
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
    "url": "https://api.mlai.au/wrapped/media/.../video.mp4",
    "download_url": "https://api.mlai.au/wrapped/media/.../video.mp4",
    "poster_url": "https://api.mlai.au/wrapped/media/.../poster.jpg",
    "content_type": "video/mp4",
    "size_bytes": 14200311,
    "filename": "mlai-wrapped-2026.mp4",
    "expires_at": "2026-12-23T03:15:00Z"
  },
  "share": {
    "public": true,
    "url": "https://chat.mlai.au/wrapped/4mN0c1kq2Zx8Wb7R",
    "caption": "The people who made my year at MLAI 💛 Here’s my 2026 in photos. #MLAIWrapped"
  },
  "failure": null,
  "requested_at": "2026-12-23T01:02:03Z",
  "updated_at": "2026-12-23T02:58:10Z"
}
```

| Field | Notes |
| --- | --- |
| `available` | With no active request, true only if the member can start a camera check or a photo upload. With an active request, whether sharing may be enabled. Check `photo.live_capture` and `photo.upload` separately. Keep controls to stop sharing or delete an existing request even outside the rollout. |
| `seasonal` | Show the Wrapped hero in place of the welcome card on Community home for eligible members, including those continuing this season’s video. Missing or false keeps the usual welcome. |
| `year` | The year of the request this status describes. With no live request, the Wrapped year the backend is serving. |
| `state` | One of the states above. |
| `working` | True while matching, queued, making or awaiting help. Poll while true and refresh when returning from the browser. |
| `poll_after_seconds` | How long to wait before the next `GET`: `5` for `matching` and `making`, `30` for `queued` and `needs_attention`, otherwise `null`. |
| `progress_label` | Plain text for the current step. May include an estimated wait. |
| `name` | The name that appears on the video. It is the member's MLAI Chat profile name, or their account name when the profile has none, at opt-in and cannot be edited here. Empty before opt-in and after withdrawal. |
| `character` | Always false on new requests. Historical requests may have used a personalised character. |
| `consent` | Current notice and version. Require a supported version before launching. The member agrees on the camera page. While the temporary photo upload is on and the camera check is off, this is the upload notice instead (version `wrapped-au-upload-2`, item `photo_match`: "Use the selfie I upload to find me in photos from MLAI events and automatically make my private video."), which the member agrees to on the Wrapped screen before uploading. |
| `photo` | Require `live_capture` to open a new camera check. Require `upload` to offer the temporary photo upload (`POST wrapped/upload/`): it is true only when the upload switch is on and the member may send a photo now (no request, or one waiting for another photo, with attempts left). Missing means unavailable. While `upload` is true, `content_types` lists the accepted types (`image/jpeg`, `image/png`) and `max_bytes` (8 MiB) the largest photo; otherwise `content_types` is empty. `max_dimension` is the side the backend scales the photo down to; the client may downscale to it first. While the upload is on and the camera check is off, `progress_label` and `failure.message` ask for another photo rather than a camera check, including media-intel's reasons a photo could not be used. |
| `stats` | The member's numbers as they were at opt-in, in display order. Zero and unknown values are left out. Empty before opt-in and after withdrawal. |
| `badges` | Badges earned in the year that other members can see, newest first. `id` matches the badge art file name in the apps. Empty unless the member's profile is published. |
| `confirm_step` | Always null |
| `candidates`, `photos`, `excluded_photos` | Always empty. No gallery or individual photos are returned to the member. |
| `queue` | media-intel requests in `queued` (and in `making` while a retry waits its turn): `{"position", "ahead", "estimated_start_seconds", "estimated_ready_seconds"}`. `position` 1 is next; videos are made one at a time across MLAI. The estimates are media-intel's own, from how long recent videos took; any may be `null`. `progress_label` then says the place and the wait in minutes. Otherwise `null`. |
| `video` | Only when `state` is `ready`, otherwise `null`. The links are signed and expire at `expires_at` (15 minutes); fetch the status again for fresh ones. For a video media-intel made, each link is the backend's own (`/wrapped/media/…`): following it answers `302` to a fresh media-intel link that works for 60 seconds, so open or fetch it when the member acts, not ahead of time. `download_url` is then the same as `url`, with no attachment header: save the file under `filename` in the client. A `503` with `Retry-After` means media-intel is briefly unavailable; `404` means the link expired or the video is gone (fetch the status again). For an operator's historical upload the links are Google Cloud Storage links and `download_url` is served as an attachment named `filename`. |
| `share.public` | Whether anyone with the link can watch. |
| `share.url` | The public share page, or `null` while sharing is off. |
| `share.caption` | Suggested post text for share buttons. |
| `failure` | `null`, or `{"code": "...", "message": "..."}` for `needs_photo`, `needs_attention` and `failed`. `message` is written for the member. Codes: `photo_unusable`, `photo_expired`, `not_found_in_photos`, `could_not_make`, or an operator's own code; for media-intel requests also `weak_match` (repeat the camera check, or wait for the team), `claimed` (wait for the team) and `could_not_start` (wait for the team); for requests made from a tagged person also `not_tagged` and `name_ambiguous` (wait for the team). |
| `requested_at`, `updated_at` | `null` in state `none`. |

### `GET wrapped/`

Always `200` with the status object. Poll it while `working` is `true`.

Reading it may start the member's Wrapped from their tagged person, with no
photo and nothing for the client to do: see
[Opening Wrapped starts it](#opening-wrapped-starts-it). The answer is then
already `queued`, `making` or `ready`.

### Live camera

Send only `{"consent_version":"wrapped-au-3"}` to `POST wrapped/capture/`.
Do not submit a consent flag on the member’s behalf. The server returns
201 with `url` and `expires_at`. This does not start capture or matching.
Open only the configured API origin and exact `wrapped/camera/` path in the
system browser. The page removes the 43-character ticket fragment immediately.
Never log the ticket, proof, request bodies, media or face features.

The camera page posts the ticket to its same-origin `step/` endpoint without
account cookies. The server checks the initiating session, device binding,
membership, account, year, version, request state and active grant. The
response contains the member name, year, seconds remaining, a random turn
direction and blink count, and a proof. A new link invalidates the old one.
Cancellation in the app revokes the grant. The page stops camera tracks and
clears unsubmitted images on cancellation, hiding or timeout.

The camera page shows the member’s name, the number of images and the
reason for the check before asking for camera access. The expandable
notice explains providers, processing requirements, retention and sharing. Only an explicit start
enables capture and automatic submission. The member can cancel during
capture. Once all prompts succeed, the camera stops and the page sends
`ticket`, `proof`, `consent: true` and five or seven base64 JPEG frames.
Only one request can consume the grant. The API caps the body at 950,000
bytes. An isolated CPU process checks the frame limits (96 KiB and 640 px),
exactly one face, requested movement and face consistency against the centred
third frame. This deters single-photo reuse. It cannot prove identity or
eliminate forged video.

Turn directions are the member’s own. Only the preview is mirrored. Both
the page and verifier measure the turn along the eye line in the actual
frame proportions. Hold each pose until the prompt changes. A visible face
that turns too far or takes time to come back stays tracked without being
captured. A tracking gap over 650 ms, a second face, a frame size change or
the 25-second motion deadline restarts the sequence. Cancelling or reaching
the 60-second camera timeout clears unsent shots and requires another start.

Only a fresh JPEG of the centred frame goes to the approved matcher, in
memory during the request. No camera image or face measurement goes into
the database, a storage bucket or a worker queue. The matcher must confirm
disposal before the show can start. A response of `state: received` alone
does not confirm disposal. If verification or matching is unavailable,
the camera page asks the member to try later. Only a failed motion check
suggests adjusting the lighting. If the response is lost, the page directs
the member to check progress in Chat. It never resends the frames.
The backend rechecks the active session and request state before saving the
request. It records consent, a disposal event, a snapshot of member stats
and badges and, once the video starts, the event labels of its photos.
No reusable person identifier is stored. On a successful submission from the
web app, the camera page tries to close its temporary tab. If the browser
keeps the tab open, or the member started in a native app, it directs them
back to MLAI Chat. The client refreshes authenticated status on return.

### Photo upload (temporary)

A stopgap while the camera check is off. It is served only while
`COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED` is `true` (with the master
switch, automatic shows and the approved Australian matcher) and the camera
check is not open. The two paths never run together: while the camera check
is open (`COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED` on, with its
verifier), the camera check wins. `photo.upload` is then `false`, the status
serves the camera notice and camera wording, and `POST wrapped/upload/`
answers `409 upload_unavailable` telling the member to use the camera check.
Offer the upload only when `photo.upload` is `true`. The camera check comes
back by setting live capture to `true`; set the upload switch to `false` as
well to retire the upload.

`POST wrapped/upload/` as `multipart/form-data` with exactly these fields:

| Field | Value |
| --- | --- |
| `photo` | One file: a JPEG or PNG selfie of the member, at most 8 MiB, 64 to 4096 pixels a side |
| `consent_version` | `consent.version` from the status object: the upload notice's `wrapped-au-upload-2`. The camera notice's `wrapped-au-3`, and the earlier `wrapped-au-upload-1`, are refused with `409 consent_version_changed` |
| `consent_photo_match` | `true`, sent only after the member agrees to the `photo_match` consent item |

Any other field or file is refused with `400 invalid_request`. The answer is
`201` with the status object, normally in `queued` or `making` (or
`needs_attention` or `needs_photo` when no tagged person has the member's
name); poll `GET wrapped/` as for the camera check. The video is made from
the member's tagged person
([Made from your tagged person](#made-from-your-tagged-person)). The photo
is checked and re-encoded as below, then sent only when nobody in People has
the member's name, and then only to media-intel's disposable photo match
described next; otherwise it is dropped unsent. A member in `needs_photo`, `failed` or a weak-match
`needs_attention` sends another photo the same way; each counts against
`max_attempts` like a camera check.

The photo takes the camera check's path from the verified frame onwards
(`wrapped.start`): the same rollout and audience eligibility, the
same Australian destination checks, the single disposable query to
media-intel's `find_person_by_photo` (which must declare `au-ephemeral-v1`
and confirm it discarded the photo), the same automatic match and show start,
and the same write throttle and attempt limit. The backend reads the body in
memory only (never a temporary file), checks the type and size from the
header, turns the photo upright and re-encodes it as a JPEG of at most
`max_dimension` pixels with no metadata, and sends only that. The photo is
not written to the database, a bucket, a worker queue or a log. Under the
member lock the backend rechecks that the request and the rollout did not
change while the photo was matched (`409 request_changed`
otherwise). The request's `started` or `photo_sent` event records
`"via": "photo_upload"`, so the audit trail shows that no camera check ran.

**Accepted risk.** Without the camera check nothing shows that the photo is
of the member who sends it. Anyone signed in can upload another person's
photo, and if media-intel matches it they get a private Wrapped of that
person's event photos. This was stated and accepted for the temporary
upload. Media-intel's own match rules (one strong candidate, no claimed
person) still apply. Switch the upload off to close the risk.

The upload has its own consent notice and version (`wrapped-au-upload-2`),
which describes the uploaded selfie rather than a camera check. The request
row, its `started` or `photo_sent` event and the member's
`wrapped_photo_match` consent record carry that version. The camera check
keeps `wrapped-au-3`. Both versions authorise the automatic match and render,
as do requests already recorded under the earlier `wrapped-au-2` and
`wrapped-au-upload-1` (see [Automatic event matching](#automatic-event-matching));
`wrapped-au-1` still does not. A request started under one version can be
retried through either path, but each retry carries the consent version of
the path it uses, so switching paths always takes fresh consent to that
path's notice.

### Made from your tagged person

The captain tags people by name in media-intel's People and makes their
Wrapped cuts there (`create_wrapped`). Since 2026-12-31 a member's Wrapped is
their tagged person's cut (`wrapped_people.py`, request maker `mi_people`).
The earlier show route (`start_wrapped_show`) needed a show pack and approved
folders the workspace doesn't have, so it no longer starts; shows already
started are still followed and withdrawn by `wrapped_media_intel.py`.

1. **Match by name.** When the member starts (camera check or upload), their
   Chat profile name and account name are compared with every named person
   in the workspace's People, and with the name each existing Wrapped cut was
   made for (`<name> - MLAI Wrapped <year>`). Case, accents, spacing,
   punctuation and leading honorifics (`Dr`, `Prof`, `Mr`, `Ms`…) are
   folded. Only one person in total is a match. Several people are never
   guessed between: the request goes to `needs_attention` with
   `failure.code` `name_ambiguous` and waits for an operator. Every named
   person counts as an MLAI person; there is no other filter.
2. **Nobody has the name: the photo.** The member's camera shot or upload
   goes once to media-intel's `find_person_by_photo` with the same
   Australian, discard-confirmed checks as before (`au-ephemeral-v1`, the
   disposal receipt), and its result is read with the query id. A single
   `strong` candidate who is still unnamed is linked, and the worker names
   them in People with the member's display name, up to 80 characters
   (`name_person`), before making the Wrapped; it re-reads People first and
   never renames a person someone named meanwhile. The request records the
   exact name it wrote (`show.tagged`), so deleting the Wrapped can clear
   it. A strong candidate already named as someone
   else, or several strong candidates, wait in `needs_attention`
   (`name_ambiguous`). A weak match, no match or a photo problem asks for
   another photo in `needs_photo` (`weak_match`, `not_found_in_photos`,
   `photo_unusable`) with the existing words and attempt limit.
3. **The person's cut.** Their newest Wrapped cut is reused as it is. Only a
   person with none gets a new one from `create_wrapped`, made like the
   existing ones: `sequence` `story`, animated cards, `music` `made`,
   `intro_line` `MLAI Wrapped <year>`, the cut named
   `<display name> - MLAI Wrapped <year>`, and the stat sheet and project of
   the newest existing Wrapped (without the sheet if it has no row for them).
   The worker then swaps in its animated cards and music with
   `place_wrapped_cards` as they become ready (waiting at most about
   20 minutes).
4. **The video.** The cut's `full` render (`start_render`, which hands back a
   render already queued, running or done for the same version, then
   `get_render`) is the member's video. A finished render of an older version
   of the cut is rendered again once. Its first bytes and size are checked
   once through a pinned-origin link; the file stays in media-intel. Each
   `video.url` the member follows asks `get_render` for a fresh 60-second
   download link. The poster is the generic share card (no photo). The
   status object, links and share page are unchanged; while rendering,
   `progress_label` shows the render's percentage.

media-intel's database struggled under load, so the worker spaces the heavy
calls: at most one `create_wrapped` or `start_render` every 30 seconds across
workers (a cache key); a request whose turn hasn't come is read again
shortly. Reading renders and cards is not limited.

The link is kept on the request row (`show`: the person id, how it was
linked, the cut and render ids, and whether the cut was made here); the cut
id is `show_id`. No new column or migration.

#### Opening Wrapped starts it

For a member who is already tagged, the photo is only a courtesy: a status
read (`GET wrapped/`) makes their Wrapped by itself. It does so when all of
these hold:

- Wrapped and the media-intel maker are switched on and the member may use
  Wrapped;
- they have no request for the year, or it is `failed`, `needs_attention` or
  `needs_photo` (a people-route request that `failed`, for example on a
  download host that was not yet allowed, is made again by a read at most
  once every 10 minutes and at most 3 times, counted in its `show`; after
  that, or when an operator set it `failed`, another photo or an operator
  retries it), it was made automatically,
  holds no stored photo and belongs to the pinned workspace;
- their consent stands: their request's consent version while it lasts,
  else their last `wrapped_photo_match` consent record is a grant; either
  way only a version that authorises the automatic video counts. Deleting
  their Wrapped records the consent's end, so a member who deleted it is
  never started again until they ask. A request an operator linked to the
  member's person (`linked_by: operator`) needs no consent record: no photo
  of theirs is used;
- their name points at exactly one tagged person (or an operator linked
  them).

The request is then created, or restarted in place, on the people route,
also one the retired show route left `failed` or waiting for an admin; a show
it still had is withdrawn. No new consent is asked for or recorded (an
`auto_started` event notes the consent version it rests on). The first step
runs once inside the read, as it does after a photo, so a cut that already
has a finished render is usually `ready` in that same answer; otherwise the
worker carries it on. Anyone else, unmatched, ambiguous or without standing
consent, gets the status unchanged and keeps the photo path: a member who
never opted in ticks the notice and sends a photo as before, and when their
name matches, the photo is dropped unused (`photo_not_used`).

The client needs no change, and there is no photo-free "show my Wrapped"
button: a member without standing consent still opts in through the
existing notice, because a photo-free notice would need new reviewed wording
and a client change.

Status reads stay cheap. People and the Wrapped cuts (`list_people`,
`list_wrapped`) are read at most once a minute for every member's status
together (a 60-second cache), and while nothing is cached only one read at a
time asks media-intel (the others try again on their next poll). A read
makes at most one heavy call, and only while it starts a request, still
spaced to one `create_wrapped` or `start_render` every 30 seconds. A request
already in progress or ready asks media-intel nothing on a status read. The
worker and operators always read People afresh; a cut is found from the
cached copy but never made from it.

**For the captain: `python manage.py wrapped_people_report`.** It prints, as
JSON, this year's requests waiting for a person (with any candidates),
named people no request matches, and the members' Wrapped still to be
deleted in media-intel (`wrapped_to_delete`, see Withdrawal below), each
`pending`, `in_use` (another live request shows the Wrapped the worker
would delete, `made_after` ones included, or for a name alone is linked to
that person) or `failed`: retried at `due`, waiting for an operator (a
`made_after` record that more than one Wrapped could match) or with its
name dropped unconfirmed (`name_not_cleared`, with the `person_id` still
carrying it). When media-intel can't list its Wrapped, a `made_after`
record's state comes from `due` alone and it is marked `in_use_unknown`;
the rest of the report still prints. `legacy_cuts_to_delete`
lists cuts made here for a request withdrawn before deletion was automatic,
for an operator to delete in media-intel's editor; earlier withdrawals are
not deleted automatically. `--audience` also checks every
member in the Wrapped audience who has not asked yet. `--link REQUEST_ID PERSON_ID` links a
waiting (or failed) request to a named person and starts it. A member who has
not asked yet is linked by naming their person in People with the member's
name, or by email:

**`python manage.py wrapped_link_emails < map.json`** reads a JSON object
`{"email": "person_id", ...}` on stdin. Each email finds the one active
account with it as its primary email or a verified alias, case ignored, and
the person must be named in People. The member's request for the year is
created (or relinked) on the people route with `linked_by: operator` and
consent version `wrapped-operator-link-1`, and started, so it is usually
`ready` before they open Wrapped: they see the video with no photo and no
consent prompt. A relinked request loses the earlier video and its public
link. It prints one JSON line per entry (email, person id and `linked`,
`already_linked`, `no_account`, `ambiguous`, `unknown_person`, `withdrawn` or
`kept_manual_request`) and the totals; nothing else about the member. A
relinked request's earlier Wrapped is deleted in media-intel as on
withdrawal when it was made here; one found already made belongs to that
other person and stays. Either way, a name its photo match wrote onto the
earlier person is cleared (by itself when there is no Wrapped to delete).
A request opened again for the same person keeps knowing the Wrapped it
made for them, so a later relink still deletes it. Running
it again changes nothing. A member who deleted this year's Wrapped is left
alone, and deleting it afterwards works as for anyone else. Keep the map out
of the repository.

**Withdrawal** (`DELETE wrapped/`) and **account deletion** delete the
member's Wrapped in media-intel with its `delete_wrapped` tool: the cut the
request shows, with its versions and renders (`renders/{ws}/{cut}/`), its
`wrapped_recaps` row and the animated stat cards and made music that
Wrapped created. That holds whichever way the cut came about: found
already made for the member's tagged person, or made here from their photo.
Library footage, uploads, event albums, other cuts and the person's faces
and grouping stay. When this request's photo match wrote the member's name
onto the person (`show.tagged`), that exact name is sent as `clear_name`
and media-intel clears it back to unnamed only while the person still has
it; a name an operator gave, or a person renamed since, keeps its name.
A name written before any Wrapped was chosen (the request then waited,
failed or was withdrawn) is cleared on its own: `delete_wrapped` with only
`clear_name` deletes nothing, and its receipt is `deleted: true`,
`already_gone: true`, `cut_deleted: false`, `assets_removed: 0` with no
`wrapped_id`. A request whose `create_wrapped` answer was lost (`making`,
no Wrapped id yet) is deleted by its person and time: the worker reads
`list_wrapped` and deletes that person's Wrapped created from when the
request started making it until the record was written (plus two minutes
for clock drift) only when there is exactly one; with none, only the name
is cleared; with more than one, nothing is deleted and the record waits for
an operator in the report, never retried.

The deletion is a `WrappedCleanup` record,
`media-intel:wrapped-delete/<what>[@<destination>]~<written>[/<person id>/<name>]`,
where `<what>` is the Wrapped id, `made.<person id>.<since>` or `name`,
`<destination>` is the first 16 characters of the workspace's destination
hash and `<written>` and `<since>` are Unix seconds. It is written in the
same transaction as the withdrawal or relink or, for account deletion, by
the request's `pre_delete` before the cascade, so it outlives both. It
runs once that commits and the worker retries it every five minutes until
media-intel answers with a receipt (`deleted: true` for that Wrapped, or
for none with a name alone; `already_gone` counts), also while new
requests are switched off. A record holds the written name only until
media-intel confirms, and for at most 30 days: if media-intel has not
confirmed by then, the name is dropped from the record (its tail keeps only
`/<person id>`), it is no longer sent, the Wrapped's deletion keeps being
retried, and the report shows the record `failed` with `name_not_cleared`.
Once that Wrapped is deleted the record stays, as a name alone with only the
person's id (`name@<destination>~<written>/<person id>`), never run again,
so the report keeps showing that the name may still be on the person until
an operator clears it in media-intel and removes the record. While another
live request still shows the same Wrapped, or for a name alone is linked to
that person, the deletion waits for it, checked hourly. A
`wrapped_to_delete` event (no name) notes each one on a request that is
withdrawn or relinked rather than deleted.

### Automatic event matching

This describes the earlier show route, which no longer starts.

Media-intel searches its approved event library internally. Only one strong
match may proceed. An ambiguous match cannot start a video. Every photo
media-intel matches to the member from an MLAI event in the Wrapped year (an
event in the CRM's event list for that year) is used. The member does not
need a registration or check-in at the event. A photo's normalised title and
local date (`YYYY-MM-DD`, or `YYYY-MM` when unique) must identify a single
calendar event; photos from any other event are removed.

The earlier wording (`wrapped-au-2` for the camera, `wrapped-au-upload-1` for
the upload, and `wrapped-au-1`) said photos came only from events where the
member checked in. Requests recorded under those versions keep that filter:
only events where the member has a CRM registration with `checked_in_at` set
in the year (through their linked contact, or an unclaimed contact with their
email) count, the match fails if they have none, and a render is delivered only while every approved event is still
a check-in. Clients still sending those versions for a new request get
`409 consent_version_changed` and must show the current notice; a retry
records the current version and uses every matched photo.

**Accepted risk.** Without an event check-in nothing confirms the member was
at the events in a matched photo, so a wrong match, or a photo of someone
else sent through the temporary upload, brings that person's event photos
into the video. This was stated and accepted when the check-in requirement
was removed. Media-intel's own match rules still apply.

The backend removes every ineligible asset, reads the plan back and verifies
the same person, exact remaining assets and event labels.
Only a non-empty, unchanged plan can start a stock-artwork render. The provider
must also reject any change at start. No candidate faces, thumbnails or
individual asset IDs go to the member. On a lost response the worker reads
the show before acting. It never submits a second render after an uncertain
start. Previous `wrapped-au-1` opt-ins can finish an already approved render
but cannot authorise a new one. Sharing remains off until separately enabled.

### Sharing a file or a link

**Share video** hands the MP4 to the system share sheet on supported
devices. Mobile also supplies a suggested caption if the receiving app
accepts one. File sharing, copying the suggested caption, downloading or
saving to Photos never publishes a link. The member chooses a destination.
On the web, check file support with the browser and allow a second tap
if the download outlasts the browser’s sharing permission. Otherwise show
the download and caption actions. Test CORS with the actual web app origin
before rollout: a media-intel video is fetched from media-intel's file origin
(the last `COMMUNITY_CHAT_WRAPPED_AU_ORIGINS` origin) after the backend's
redirect, and the client's own content policy must allow that origin for
media and images.

**Public link** is separate and off by default. Enabling it allows anyone
with that URL to watch, including social previews. Chat offers link copying,
LinkedIn, X and a QR handoff on desktop and web. The QR uses the public
page, never a short-lived storage link. No automatic posting.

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

For a request made from a tagged person, see
[Made from your tagged person](#made-from-your-tagged-person): its Wrapped is
deleted in media-intel (`delete_wrapped`) rather than a show withdrawn.
Otherwise: revoke pending camera access, clear the show, snapshot and public link,
withdraw consent, and schedule the show, video, poster and any historical
selfie for removal. The backend attempts cleanup after commit and retries
failures in the worker. The response is 200 with `withdrawn` or `none`.
For a video media-intel made, withdrawing the show in media-intel is what
deletes the video and poster: the backend holds no copy. Such a request
schedules no Google storage cleanup at all unless it still holds a file an
earlier release stored, so deleting it, or the account, needs no bucket.
This works after viewing or downloading, outside the rollout and for the
reachable previous year. A member can start again.

The share page stops working immediately. A successful API response
acknowledges withdrawal and starts cleanup. If the bucket pin changes,
the worker keeps retrying against the original target until configuration
is restored. It cannot count a different, empty bucket as a successful
delete. The renderer must return the matching show ID with `withdrawn: true`
or the external reference with a non-negative integer count. A documented
“no such show” response also counts. Check the processor’s actual removal
of generated files separately. The member's own links to a media-intel
video stop at once; a media-intel link already handed out works for at most
60 seconds. Previously issued Google storage links to a historical upload
may work for up to 15 minutes. Deletion leaves the original event photos,
copies already downloaded or posted, and non-image audit and cleanup
records. Do not promise that every storage system has acknowledged deletion
when this endpoint returns.

### Errors

Errors are JSON `{"error": "<code>", "detail": "<sentence for the member>"}`.
Authentication failures and throttling (`429`) use the standard account-API
bodies.

| Status | `error` | When |
| --- | --- | --- |
| 404 | `wrapped_unavailable` | Wrapped is off or the account is outside the rollout |
| 410 | `automatic_wrapped` | Retired manual confirmation route |
| 409 | `consent_version_changed` | `consent_version` is not the current wording. Refresh status and show the new wording |
| 410 | `live_capture_required` | Standalone upload retired. Use the updated client |
| 503 | `upload_unavailable` | The temporary photo upload is off or the matcher is not approved |
| 409 | `upload_unavailable` | Photo upload: the camera check is open (use it instead) |
| 400 | `photo_required` | Photo upload: no photo, or an empty one |
| 400 | `photo_invalid` | Photo upload: not a readable JPEG or PNG, or a side under 64 or over 4096 pixels |
| 413 | `photo_too_large` | Photo upload: the photo is over 8 MiB |
| 409 | `request_changed` | Photo upload: the request or rollout changed while the photo was matched. Refresh and try again |
| 503 | `capture_unavailable` | Camera checks are temporarily unavailable |
| 409 | `restart_required` | An earlier request needs deletion or cleanup |
| 503 | `check_unavailable` | Camera checks were paused or the verifier could not finish. Try later |
| 503 | `private_match_unavailable` | Matching failed or disposal could not be confirmed. Try later |
| 400 | `check_failed` | Capture could not be verified. Request a fresh link |
| 409 | `photo_attempts_exhausted` | Three photos were already sent for this request and none could be used. Offer "ask the team" |
| 409 | `wrong_state` | The call is not allowed in the current state. The body also carries `state` |
| 400 | `invalid_request` | A malformed body |
| 404 | `photo_not_found` | `photos/<n>/` is retired |
| 503 | `storage_unavailable` | Private storage could not be reached. Retry |

### Limits

Reads share the `community_chat_wrapped` throttle (`COMMUNITY_CHAT_WRAPPED_RATE`,
default 120 a minute per account). `capture/`, `upload/`, `confirm/`, `share/`
and `DELETE` share `community_chat_wrapped_write` (`COMMUNITY_CHAT_WRAPPED_WRITE_RATE`,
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
| `GET /wrapped/<code>/video.mp4` | `302` to the video: a fresh media-intel link that lasts 60 seconds for a video media-intel made, or a signed storage link that lasts 15 minutes for a historical upload. `503` while media-intel is briefly unavailable |
| `GET /wrapped/<code>/embed` | A bare player, used by X's player card |
| `GET /wrapped/<code>/make` | Counts the press, then `302` to `COMMUNITY_CHAT_WRAPPED_INVITE_URL` |
| `GET`, `POST /wrapped/<code>/report` | "Report this video" confirmation; the admin view counts submitted reports |
| `GET /wrapped/share.css` | The page's stylesheet |

Every route answers `404` unless the request is `ready` and the member has
sharing on. The page is marked `noindex`. Its content policy allows video
from Google storage and from the pinned media-intel origins.

The backend also serves the member's own media links at
`GET /wrapped/media/<token>/video.mp4` and `GET /wrapped/media/<token>/poster.jpg`
(see the status object's `video`). They need no sign-in or share link: the
token is signed, names one request, one file and (by a keyed fingerprint,
never media-intel's ID) its show, and lasts 15 minutes. Each answers `302` to a fresh media-intel link with
`Cache-Control: no-store`, `404` once the token expired or the request is no
longer `ready`, and `503` while media-intel is briefly unavailable. One
media-intel link is handed out again for up to 20 seconds, so a busy share
page asks media-intel at most that often; no link is ever written to the
database. If media-intel says the show no longer exists (an owner withdrew it
there), the request fails with `could_not_make` and its public link stops.

For live camera requests, `poster.jpg` renders the first name, year and
Roo into a 1200 × 630 JPEG on demand. Only generic artwork is cached.
The cover uses a generic label when the name doesn't fit the font.
The title uses the first name. The cover includes no event photo, full
display-name field, camera image, stats or badge. The video itself can
contain a full name and group photos. The HTML, redirect and cover have
`Cache-Control: no-store`. Other services may still keep copies of a
social preview or the entire video. Historical links retain their original
poster. The sign-in-free pages have no third-party scripts.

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
committee can see whether sharing brings people in. Reports appear in the admin count. New
camera requests do not send Slack alerts.

## Admin endpoints

Base path `https://api.mlai.au/api/v1/community-chat/admin/wrapped/`. They use
the MLAI Chat Admin gate (an MLAI admin on their own verified device
installation) and additionally need the `admin` role or a superuser.
Everyone else gets `403 not_authorised`. An unknown request ID
answers `404 not_found`, and a malformed body or query `400 invalid_request`.
Every action is written to the request's event history.

While a media-intel show is live for a request, operators leave it to
media-intel: `upload/` and every `state/` except `failed` answer
`409 made_by_media_intel` (`409 automated_request` once its video is ready).
`failed` stops it: the show is withdrawn in media-intel, which deletes its
video and poster, and the request fails. New camera checks have no portrait for an
operator to download. After a refused automatic start an operator can
ask the member to repeat the check.

| Call | Purpose |
| --- | --- |
| `GET admin/wrapped/?state=queued&year=2026&limit=50&after=<id>` | List requests, oldest first within a state |
| `GET admin/wrapped/<id>/` | One request with its event history |
| `GET admin/wrapped/<id>/selfie/` | A five-minute link for historical operator requests only |
| `POST admin/wrapped/<id>/upload/` | Declare a finished video and poster; returns signed upload links |
| `POST admin/wrapped/<id>/upload/complete/` | Verify the uploaded files and make the request `ready` |
| `POST admin/wrapped/<id>/state/` | Mark `making`, `needs_photo`, `needs_attention`, `failed` or back to `queued`; `failed` also takes down a ready video |

### The admin request object

Example of a historical operator request.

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

- **List**: `{"requests": [...], "counts": {"queued": 3, "ready": 12, "withdrawn": 2}, "generated_members": 13, "next_after": null}`.
  Pass `next_after` as `after` to read the next page.
  `state` is optional and repeatable; `year` defaults to the current Wrapped
  year; `limit` is 1 to 100.
  `generated_members` counts distinct members with at least one `video_ready`
  event for that Wrapped year across all pages and states. It includes both
  automatic and operator-made videos. Replacements and repeat requests count
  once. Deleting a Wrapped leaves the count intact. Deleting the account removes
  its history and its contribution. Use `counts.ready` for currently ready requests.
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

### Existing requests

Never use a historical upload to initiate a new match. Previously completed
videos keep their withdrawal and sharing controls. In-progress pre-camera
automatic jobs are held and their thumbnails cannot be read. Review any
existing backlog privately before rollout. Members may withdraw and restart.
To remove a reported shared video an operator can mark it failed.

## Rollout

| Setting | Default | Meaning |
| --- | --- | --- |
| `COMMUNITY_CHAT_WRAPPED_ENABLED` | `false` | Master switch. Off refuses opt-in and turning sharing on (`available: false`). Status, turning sharing off, withdrawal, the share page and cleanup keep working, so switching off never strands a member's data or a public link. Production sets it through the deploy (see [Production deploy](#production-deploy)) |
| `COMMUNITY_CHAT_WRAPPED_AUDIENCE` | `pilot` | `allowlist`: only `COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS`. `pilot`: the allowlist, MLAI admins and committee, and volunteers. `members`: every approved member. Production sets it through the deploy (see [Production deploy](#production-deploy)) |
| `COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS` | empty | Comma-separated account IDs that are always in the rollout |
| `COMMUNITY_CHAT_WRAPPED_YEAR` | `2026` | The year members opt in for. Do not move it from `2026` until year rollover has been designed (see below) |
| `COMMUNITY_CHAT_WRAPPED_ALERT_CHANNEL` | empty | Optional Slack channel for historical requests only. Review the admin queue for current requests |
| `COMMUNITY_CHAT_WRAPPED_SHARE_BASE_URL` | `COMMUNITY_CHAT_FRONTEND_URL` | Public origin of the share page |
| `COMMUNITY_CHAT_WRAPPED_INVITE_URL` | `https://mlai.au/community` | Where "Make your own" goes |
| `COMMUNITY_CHAT_WRAPPED_X_PLAYER_CARD_ENABLED` | `false` | Send X's player card tags instead of the large image card |
| `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED` | `false` | Enable automatic shows with the configured media-intel connection. Production sets it through the deploy (see [Production deploy](#production-deploy)) |
| `COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED` | `false` | Enable guided capture and automatic matching. Requires both switches above, a working verifier and the Australian processing configuration. Production sets it through the deploy (see [Production deploy](#production-deploy)) |
| `COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED` | `false` | Temporary. Let members start from one uploaded selfie with no camera check (see [Photo upload (temporary)](#photo-upload-temporary), including the accepted impersonation risk). Has no effect while the camera check is open: live capture wins and the upload is refused. Requires the master switch, automatic shows and the Australian processing configuration, but not the verifier. Production sets it through the deploy (see [Production deploy](#production-deploy)) |
| `COMMUNITY_CHAT_WRAPPED_AU_ORIGINS` | empty | Comma-separated HTTPS origins in order. Camera API, media-intel, optional file origin (where media-intel's links to a finished video and poster point). Uploads must use the media-intel origin. The backend follows no redirects; members' players and the share page are sent to the media-intel and file origins. Production sets it through the deploy (see [Production deploy](#production-deploy)) |
| `COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE` | empty | Approved Australian workspace. Must match the selected connection. Production sets it through the deploy (see [Production deploy](#production-deploy)) |
| `COMMUNITY_CHAT_WRAPPED_AU_BUCKET` | empty | Not needed: videos media-intel makes stay in media-intel, and nothing gates on this. Only a host that holds copies an earlier release made in a dedicated Australian bucket keeps the name here, so those copies stay readable and deletable. Production may carry it through the deploy (see [Production deploy](#production-deploy)) |

Do not move `COMMUNITY_CHAT_WRAPPED_YEAR` from `2026` until year rollover has
been designed. After it moves, a member who kept an earlier year's Wrapped
sees that request as their status, with nothing telling the client that they
can opt in for the new year. Once they do opt in for the new year, the earlier
year's public link cannot be switched off or deleted unless they first delete
the new year's Wrapped.

A volunteer, for the pilot, is a member with an approved volunteer recognition
or a recorded volunteer check-in. A member who already has a request keeps
access to it (status, sharing and withdrawal) when the audience narrows.

Review the new camera consent and retention policy before enabling live capture.
Change the wording version whenever the policy changes.

### Connect media-intel

Configure the same deployment on the web service and the Wrapped worker.
Keep live capture and automatic shows disabled during setup. Request a
workspace-scoped credential through the deployment secret store. The
dedicated connection needs only the five show tools listed below. It does
not need the permission to upload a bulk stat sheet.

| Setting | Value |
| --- | --- |
| `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_BASE_URL` | Reviewed HTTPS service origin, without `/api/mcp` |
| `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_WORKSPACE_ID` | Workspace with the 2026 show pack and approved event folders |
| `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ACCESS_TOKEN` | Secret bearer token for this workspace |

Set all three together. A partial connection blocks requests and cleanup.
When all three are empty, the existing shared `MEDIA_INTEL_*` settings are
used. Setting the dedicated credentials leaves the admin stat sheet exporter
unchanged. Preserve the workspace and origin while any show exists there,
ready videos included: a ready video is played from its show, and its
deletion withdraws that show. Keep any earlier bucket name until its copies
are gone. New jobs and outstanding deletions keep a digest
of the origin and workspace. A different workspace cannot acknowledge
their removal. Restore the original destination if a job stops after a
configuration change. The token can rotate independently.

After the infrastructure review, pin the same service and workspace in
`COMMUNITY_CHAT_WRAPPED_AU_ORIGINS` and `COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE`.
Run these checks inside the deployed web and worker containers.

```sh
python manage.py check_wrapped_matcher
python manage.py check_wrapped_matcher --probe
```

The first command reads configuration and checks for the verifier executable.
The second opens one empty query with `find_person_by_photo`. It sends a generated grey JPEG only if the grant
accepts JPEG and declares the required privacy contract. It never looks up
members, reads an existing image, invokes a render or changes a switch.
Neither checks a bucket: finished videos stay in media-intel. Both commands
exit nonzero for missing prerequisites.

| Matcher result | Interpretation |
| --- | --- |
| `unchecked` | No probe requested or the service pins did not match |
| `unauthorised` | Check the credential and workspace grant |
| `private_match_unavailable`, `incompatible_upload` or `unapproved_destination` | The query did not offer a usable private upload. No JPEG was sent |
| `missing_disposal_receipt` | No valid acknowledgement for this query. Keep capture disabled |
| `disposal_acknowledged` | The service acknowledged the test image. Actual disposal, location and rendering still require independent checks |

Verify the service's `specs/036-wrapped-show-job` contract in a controlled
workspace. `start_wrapped_show` takes a disposable query reference.
`confirm_wrapped_show` selects one strong candidate, removes ineligible
photos, then starts the verified plan with stock artwork. `get_wrapped_show`
must return the same show ID for every read, including fresh poster links.

**Where the finished video lives.** The backend keeps no copy. Once a show is
`ready`, the worker reads its first video bytes and the poster through the
show's links, checks they are an MP4 and a JPEG within the size limits, and
records only their type, size and the poster's dimensions. The video is read
with a `Range` request: the total size its server states (`Content-Range` on a
`206`, or `Content-Length` when the server ignores the range) must equal the
show's `video_bytes`, which must be within the limit. A mismatch, or a server
that does not state the size, fails the request without reading the rest. The show is not
withdrawn: media-intel keeps its video and poster
(`ws/{workspace}/wrapped-shows/{show}/` on its Sydney storage) until the show
is withdrawn, and every read of a ready show gives fresh 60-second links
(specs/036). Members and the share page are sent to such a link on
demand. The member's deletion, an operator's `failed`, account
deletion and a failed delivery withdraw the show, which deletes both files.
`withdraw_wrapped_show` must confirm the same show ID and deletion, or
return the request reference and a count for cleanup after a lost start.
Check that no orphan queries or render copies remain. The three legacy
steps of uploading a saved portrait, selecting photos manually and drawing
a character from the portrait are unavailable for new requests.

### Production deploy

The production deploy (`.github/workflows/deploy.yml` and `deploy.sh`)
copies these settings from GitHub into the host `.env`, which the web
service and the Wrapped worker both read:

| Setting | GitHub source | Release rule |
| --- | --- | --- |
| `COMMUNITY_CHAT_WRAPPED_ENABLED` | Repository variable | `true` or `false`. The master switch. The deploy also starts the Wrapped worker when it is `true` |
| `COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED` | Repository variable | `true` or `false`. Set on its own: no other switch turns it on |
| `COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED` | Repository variable | `true` or `false`. Set on its own: no other switch turns it on, and it turns no other on. Live capture overrides it while the camera check is open |
| `COMMUNITY_CHAT_WRAPPED_AUDIENCE` | Repository variable | `allowlist`, `pilot` or `members` |
| `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED` | Repository variable | `true` or `false`. `true` must come in the same release as the connection and pins it uses (see below) |
| `MEDIA_INTEL_BASE_URL` | Repository variable | Lowercase HTTPS origin, with no path or trailing slash. With the shared connection, must be set together with `COMMUNITY_CHAT_WRAPPED_AU_ORIGINS` |
| `MEDIA_INTEL_WORKSPACE_ID` | Repository variable | With the shared connection, must be set together with `COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE` |
| `COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE` | Repository variable | Must equal the workspace of the connection Wrapped uses |
| `COMMUNITY_CHAT_WRAPPED_AU_ORIGINS` | Repository variable | 2 or 3 comma-separated lowercase HTTPS origins, with no paths or spaces. The first must equal `https://api.mlai.au`, the `DEFAULT_BACKEND_URL` the deploy sets on the host. The second must equal the origin of the connection Wrapped uses |
| `COMMUNITY_CHAT_WRAPPED_AU_BUCKET` | Repository variable | Optional, and not needed for automatic shows. A GCS bucket name of 3 to 63 lowercase letters, digits, dots and hyphens, carried only to keep the name of a bucket that holds an earlier release's copies |
| `MEDIA_INTEL_ACCESS_TOKEN` | Repository secret | A media-intel personal access token (`mi_pat_…`) |

`deploy.sh` checks these rules with `scripts/validate_wrapped_deploy_config.py`
before it syncs files or writes anything to the host. A release that breaks
a rule stops there. Errors name the setting but never print its value. If a
variable or the secret is unset or empty, the deploy leaves the host's own
value alone, so a missing variable never switches Wrapped on or off or clears
a working connection. To turn a switch off, set its variable to `false`.
Turning shows off leaves the connection in place for cleanup. Deleting a
variable keeps whatever value the host already has.

#### Turning the member flow on

Members can start a camera check only when every gate below is open. The
deploy carries the first five. The temporary photo upload needs the same
gates with `COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED=true` in place of
live capture, and no verifier. To open either path to every approved member,
also set `COMMUNITY_CHAT_WRAPPED_AUDIENCE=members`. The checks after the table are not
configuration, and the deploy cannot make them pass.

| Gate | Set by |
| --- | --- |
| `COMMUNITY_CHAT_WRAPPED_ENABLED=true` | Repository variable |
| `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=true` | Repository variable |
| `COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED=true` | Repository variable. Turn it on only after the camera consent and retention review |
| The media-intel connection | The shared `MEDIA_INTEL_*` variables and secret, or a dedicated connection on the host |
| `COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE` and `COMMUNITY_CHAT_WRAPPED_AU_ORIGINS`, matching that connection | Repository variables |

No bucket is a gate: finished videos stay in media-intel. The verifier at
`/opt/wrapped/bin/python` must exist in the deployed image. Run `python manage.py check_wrapped_matcher
--probe` in the deployed web and worker containers before announcing the
flow.

The worker drains photos and cleanup after Wrapped is switched off. If the
release sets `COMMUNITY_CHAT_WRAPPED_ENABLED=false`, the worker stops in that
deploy unless the host already has `COMMUNITY_CHAT_WRAPPED_WORKER_ENABLED=true`.
That setting stays on the host. Set it there before switching Wrapped off, as
described under [Worker](#worker).

#### Shared or dedicated connection

When none of the dedicated `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_*` settings
is set on the host, Wrapped uses the shared `MEDIA_INTEL_*` connection. The
pins must then describe it. Moving to a new media-intel origin means changing
`MEDIA_INTEL_BASE_URL` and `COMMUNITY_CHAT_WRAPPED_AU_ORIGINS` in the same
release. A release that changes one without the other stops before it
writes anything. `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=true` needs the
shared variables, the secret and both Australian pins (workspace and
origins) in the same release.

When any dedicated setting is set on the host, Wrapped uses the dedicated
connection, and the shared one serves only the admin stat sheet exporter
([volunteer API](volunteer-api.md)). The deploy never writes, clears or
replaces the dedicated settings. Before rsync, it reads the dedicated origin
and workspace from the host `.env`, and whether its token is present. Only
the origin and the workspace leave the host. The release's pins must then
describe the dedicated connection:

- The second `COMMUNITY_CHAT_WRAPPED_AU_ORIGINS` origin must equal its origin.
- `COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE` must equal its workspace.
- `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=true` needs both Australian
  pins in the same release, but not the shared variables.
- The shared variables may change on their own, to move the exporter.
- A dedicated connection that is only partly set blocks shows. A release
  that sets the pins or turns shows on stops until the host has a complete
  connection or none at all.

A pin that named the shared connection would retarget new shows and
withdrawals away from the dedicated connection, and withdrawals would fail
with `cleanup_destination_changed`. The deploy stops before writing anything
instead.

A changed origin or workspace also changes the show destination. Withdraw
pending shows before the move, because cleanup only reaches the pinned
destination. Ready videos live in their shows too: after a move they cannot
be played until the original destination is restored.

### Australian processing and disposal requirements

These settings pin a reviewed deployment. Domains and a provider response
alone cannot prove where a service runs or that it discards data. Before
setting the pins, verify the actual infrastructure and provider behaviour.

1. Confirm the camera API, ingress and TLS termination, matcher, queues,
   caches, event processing, rendering, storage and backups are in Australia.
   Disable request-body logging, disk buffering, telemetry with payloads,
   trace locals and third-party forwarding. Finished videos and posters
   stay in media-intel's own storage, so check that storage's region,
   access, lifecycle, replication, access logs and backups, and that its
   links expire after 60 seconds. The backend copies nothing into Google
   storage. A host that still holds an earlier release's copies in a
   dedicated bucket keeps that bucket's name until they are gone.
   Exclude camera, public link and `/wrapped/media/` paths from proxy logs. The Django request
   logger redacts the public share path and the app filters Wrapped routes
   and worker loggers out of Sentry. Check other log sinks separately.
   Test the new workflow with request and file access logs under controlled
   conditions. The web Home page has a separate optional analytics event
   for the US PostHog endpoint. It contains no Wrapped data. Do not claim
   all app traffic remains in Australia.
2. The matcher must implement the following protocol **before enabling
   the pilot**. `find_person_by_photo` must return a `query_id`, a one-use
   `upload_url` and `privacy: "au-ephemeral-v1"`. Without this declaration
   no image leaves the camera service for the matcher. The JPEG PUT must
   return HTTP 200 with the same `query_id` and `camera_data_discarded: true`
   after disposing of all camera images and derived face measurements.
   Anything else stops the flow before creating a show. Verify actual
   disposal on success, cancellation, timeout, crash and error. Require
   unused query results to expire and prohibit training and face enrolment.
3. Only the opaque query reference, display name, year, shareable stats,
   badges, applicable level information and request reference go into the
   new show, with `photo_consent: false`. Use stock artwork. No personalised
   character generation or external AI service receives the camera photo.
   Verify the provider refuses changed plans at start, applies exclusions
   before rendering, returns the expected dates and titles, and renders
   exactly the eligible set. Confirm `withdraw_wrapped_show` supports
   `external_ref` as well as `show_id` and removes all matching shows.
4. Use a shared Redis or Valkey cache for single-use grants. Configure the
   proxy for a 950,000-byte camera body and allow time for synchronous
   verification and matching. Deploy the static assets and worker alongside
   the API. The Docker image builds the separate MediaPipe and SFace verifier
   for Linux x86-64 from `requirements-wrapped.lock`. Other architectures
   without the verifier cannot start captures. No schema change is needed.
5. Test with consenting pilot accounts across supported devices, lighting,
   glasses and varied skin tones. Check mismatched faces, photo replay,
   expiry, cancellation, failed matches, deletion and
   link revocation. Review access and the privacy wording with each change.
   Disabling capture never restores the retired upload route.

### Worker

`python manage.py process_wrapped` runs one pass. The service
`wrapped-worker` runs every 30 seconds under the `wrapped` Compose profile.
The worker reads shows, checks each finished video and poster where
media-intel keeps them, makes the request ready (the show stays in
media-intel as the member's video), withdraws failed shows and retries
outstanding cleanup. A ready show is never read by the worker again.
It never resends camera images. It also maintains legacy deadlines,
snapshots and outstanding historical alerts. Inspect the admin queue for
`needs_attention` and reports on new requests.

When a start might have reached media-intel without its answer reaching
the backend, the pending request reference lets the worker withdraw the
show by `external_ref`. The member must repeat the check if a new match
is required. Withdrawal, account deletion and failure also schedule cleanup.
Keep the approved credentials available until cleanup has succeeded.

A withdrawal media-intel confirms removes its cleanup record for good. By
`show_id` the receipt is `withdrawn: true` with the same `show_id`; by
`external_ref` it is `withdrawn` (whether any went) and `withdrawn_count`
(how many, 0 counts) with the same `external_ref`. Until 2026-12-31 the
backend took only an integer `withdrawn` there, refused every by-reference
receipt and repeated the same withdrawal every five minutes. A show
withdrawal still to be done never holds up a member's new start: the people
route starts no show, so the cleanup runs on its own.

`deploy.sh` starts the worker when `COMMUNITY_CHAT_WRAPPED_ENABLED` or
`COMMUNITY_CHAT_WRAPPED_WORKER_ENABLED` is true. After switching Wrapped
off, keep `COMMUNITY_CHAT_WRAPPED_WORKER_ENABLED=true` until
`process_wrapped --status` shows `photos_past_deadline`, `photos_to_send`,
`shows_due`, `shows_to_withdraw`, `wrapped_to_delete` and `cleanup_pending` at zero (a
`wrapped_to_delete` record waiting for an operator stays until they delete the
Wrapped in media-intel's editor and remove the record), and
`holding_media` and `shows_live` count only ready videos (the `ready` state
count). Ready videos stay in media-intel and need no worker until they are
deleted. `cleanup_due` alone omits pending retries. Confirm removal in both
storage and the provider.

For the same member totals as the admin list, `process_wrapped --status`
reports `generated_members_by_year`, for example `{"2025": 41, "2026": 13}`.
It includes the configured year even before the first video finishes. The
command reads existing event history and returns counts without member details.
No extra analytics events or member identifiers are stored or sent.
