# Public Chat badge evidence

The relay collector submits signed-event metadata to Django under `/api/v1/community-chat/volunteer/internal/`. The collector must verify the signature, accepted relay-side operation, local tenant, uninterrupted public-channel eligibility and original human provenance before exporting a fact. The API authenticates the collector with the Volunteer receipt bearer, verifies the community against server configuration and maps the public key to the unique human account that controlled it at event time. Canonical account IDs deduplicate devices. Raw evidence and qualified events use separate origins in the existing receipt table. They carry no message text or point value.

## Scope configuration

Set `COMMUNITY_CHAT_BADGE_RELAY_PUBKEY` to the relay's authoritative signing public key. Enroll each public channel UUID in `COMMUNITY_CHAT_BADGE_RELAY_CHANNELS` using a JSON object. Its entry requires an aware `public_from` timestamp for the earliest provable, uninterrupted public coverage. An optional `repo_coordinates` array contains validated native public project coordinates. An optional numeric `update_id` and 64-hex `update_root` bind an independently verified public Pulse discussion. For Pulse, establish audience coverage as well as channel coverage. Omitted scopes collect no badge evidence. Following a withdrawal, re-enroll a genuinely public channel with a new, later timestamp. Preserve the old date and recorded coverage gaps in the rollout record. The reviewed backfill reads only ingested evidence.

## Service requests

`POST badge-relay-facts/` accepts one JSON object. Required fields are `community`, `event_id`, integer `kind`, `action`, `channel_id`, `subject_id`, `signer_pubkey` and aware `occurred_at`. Lifecycle and accepted-join events also require `actor_pubkey`. Repo operations require `repo_coordinate`; a Pulse comment requires `update_id`. The collector must resolve h-less repository events through the public project binding and verify applied merge state and maintainer authority. Backend independently enforces the bound coordinate and its owner for merges. Reopen/closure status must come from the original PR author or the validated repository owner. A subject is an event ID for roots/threads, the channel UUID for a canvas or channel lifecycle, the unique room instance UUID for a huddle, and the workflow identifier for use/creation events.

| Evidence | Required relationship |
|---|---|
| 48101 / 48102 / 48103, huddle join/leave/end | Relay-signed lifecycle. Two different humans have positively overlapping closed attendance intervals in the same instance. An end explicitly closes the final departing participant. One unit per member per instance, tiers 1 and 10. |
| 9007 / 44100 / 9, channel create/join/post or reply | Five distinct confirmed entrants during the first 30 days. Three of them posted after joining. A verified moderation archive (9002) inside that window withdraws the qualification. |
| 9, post/reply; 45001 / 45003, forum post/comment | Three other humans on one stream root, or two on one forum root. |
| 40100, canvas create/edit | An identified original creator and a later genuine edit by another human. |
| 9, Pulse comment | A reply to the bound update root, posted by someone outside the startup at comment time. The update must be published and public. |
| 30620 / 46020, workflow create/trigger | Three other human-triggered executions of the original workflow. Collector coverage requires authoritative owner and trigger provenance. |
| 1618 / 1631, PR open/merge | The same bound PR and repository. A different maintainer merged it. Later accepted non-merged status or a scoped retraction updates the result. |

A collector can submit different qualifying actions for one real event. Retries with identical metadata are idempotent, conflicting payloads return 409, malformed data returns 400, and private/unlinked sources return 202 ignored. Trusted moderator deletions (9005) and author deletions (5) refer to a target event in the same room. A signed 9002 privacy change, or `POST badge-relay-withdrawals/` with exactly `community`, `channel_id` and aware `withdrawn_at`, retires the enrolled epoch even if there was no prior member receipt. Collector-derived withdrawals are restricted to already enrolled rooms.

The historical scan dates each threshold by occurrence. The live scan follows changes to qualification rows, so late submissions retain the historical earned date. Reviewed apply and daily issuance recheck pending evidence. Moderation and privacy remove reversible holdings through the existing daily reversal pass. Already vested canvas, workflow and huddle awards retain their generic public criterion. Member projections never include a link to the room or the source message.

Run `community_chat.tests.test_badge_relay_facts` for all eight positive paths, a reviewed SHA replay, subsequent daily run, profile projection, canonical human thresholds, delayed events, and privacy withdrawal before and after vesting. Deployment still requires matching collector registration, monitored shadow receipts and the cohort-specific reviewed cutover.
